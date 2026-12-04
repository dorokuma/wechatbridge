"""Shared logic for agy, grok, and codex CLI backends.

Contains session isolation, preference persistence, output cleanup,
dangerous prompt detection, and process management helpers used by
agy.py, grok.py, and codex.py.
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import stat
import sys
import threading
import time
from collections import OrderedDict
from urllib.parse import unquote

from .config import config, host_dsh_home, is_dsh_home_explicit
from .result import (
    ErrorCategory,
    RunResult,
    RunStatus,
    status_for_category,
)

logger = logging.getLogger("wechatbridge.runner")

# ANSI escape code pattern
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
# HTML tag pattern — 白名单制，避免把代码输出里的 <String>、<T> 等泛型当标签误删
HTML_TAG_RE = re.compile(
    r"</?(?:b|i|em|strong|code|pre|a|br|div|span|p|u|s|ul|ol|li|table|thead|tbody|tr|td|th|h[1-6]|blockquote|font|center|hr)(?:\s[^<>]*)?/?>",
    re.IGNORECASE,
)

# --- Precompiled hot-path regexes (P6-D) ---
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_ENV_NAME_SPLIT_RE = re.compile(r"[._-]+")
_ASCII_CJK_TAIL_RE = re.compile(r"[a-zA-Z0-9._~%+=:-]([\u4e00-\u9fff]+)$")
_CJK_TAIL_RE = re.compile(r"[\u4e00-\u9fff]+$")
_PAYLOAD_SIZE_RE = re.compile(
    r"request\s+payload\s+size\s+exceeds\s+the\s+limit"
    r"|payload\s+too\s+large"
    r"|request\s+entity\s+too\s+large"
    r"|content[-\s]?length\s+(?:exceeds|exceeded|is\s+too\s+large)",
    re.IGNORECASE,
)
_HTTP_413_RE = re.compile(r"(?:status|code|http)\s*[:=]?\s*413\b")
_JSON_413_RE = re.compile(r'"code"\s*:\s*413')
_CONTEXT_TOKEN_RE = re.compile(
    r"input\s+token\s+count\s+exceeds\s+the\s+maximum"
    r"|context\s+length\s+exceeded"
    r"|maximum\s+context\s+length"
    r"|context\s+window\s+exceeded"
    r"|too\s+many\s+tokens"
    r"|your\s+input\s+context\s+is\s+too\s+long",
    re.IGNORECASE,
)
_ISAE_RE = re.compile(r"invalid_argument|resource_exhausted", re.IGNORECASE)
_CTX_KW_RE = re.compile(r"context|token|maximum", re.IGNORECASE)
_WORD_401_RE = re.compile(r"\b401\b")
_WORD_429_RE = re.compile(r"\b429\b")
_HTTP_429_RE = re.compile(r"(?:status|code|http)\s*[:=]?\s*429\b")
_STALLED_RE = re.compile(r"\bstalled for \d+\s*s")
_HTTP_5XX_NET_RE = re.compile(r"(?:status|code|http)\s*[:=]?\s*(?:502|503|522)\b")
_HTTP_5XX_TIMEOUT_RE = re.compile(r"(?:status|code|http)\s*[:=]?\s*(?:504|524)\b")
# Quota reset hints: "third-party quota reached … Resets in 142h4m22s."
_THIRD_PARTY_QUOTA_RE = re.compile(r"third[-\s]?party\s+quota", re.IGNORECASE)
_RESETS_IN_RE = re.compile(r"\bresets\s+in\s+(\d+[dhms](?:\d+[dhms])*)", re.IGNORECASE)
_RESET_PART_RE = re.compile(r"(\d+)([dhms])")
# Shared by agy.py / dsh.py and grok.py / codex.py respectively.
_MD_FILE_LINK_EXTRACT_RE = re.compile(
    r"\[((?:[^\[\]]|\[[^\[\]]*\])+)\]\((?:file:///|/|\.\.?/)(?:[^()\s]|\([^()\s]*\))+\)"
)
_FILE_URI_LINK_STRIP_RE = re.compile(
    r"\[([^\]]+)\]\(file:///[^)]+\)"
)
_FILE_URI_LINK_STRIP_FALLBACK_RE = re.compile(
    r"\[([^\]]+)\]\((?:file:///|/|\.\.?/)[^)]+\)"
)

# Sensitive env var prefixes to strip from child process environments
_SENSITIVE_PREFIXES = (
    "TOKEN", "KEY", "SECRET", "PASSWORD",
    "AWS", "GITHUB", "GITLAB", "CREDENTIAL",
)
# Segment names that mark a var as secret when they appear as a path part
_SENSITIVE_SEGMENTS = frozenset({
    "TOKEN", "KEY", "SECRET", "PASSWORD", "PASSWD", "PASS", "PWD",
    "AUTH", "CRED", "CREDS", "PRIVATE",
    "CREDENTIAL", "CREDENTIALS", "APIKEY", "API_KEY",
})
_SENSITIVE_SUFFIXES = (
    "_TOKEN", "_KEY", "_SECRET", "_PASSWORD", "_PASSWD",
    "_CREDENTIAL", "_CREDENTIALS", "_APIKEY",
)


_WORKSPACE_MARKER = ".workspace"


def _write_workspace_marker(base: str, name: str) -> None:
    marker = os.path.join(base, _WORKSPACE_MARKER)
    fd = os.open(
        marker,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(name + "\n")
    try:
        os.chmod(marker, 0o600)
    except OSError as e:
        logger.warning("Failed to chmod workspace marker %s: %s", marker, e)


def _workspace_name_valid(name: str) -> bool:
    """A marker may only name a direct child of session_base_dir."""
    if not name or "\x00" in name:
        return False
    if os.path.isabs(name) or name != os.path.basename(name):
        return False
    return name not in (".", "..")


def resolve_workspace_dir(base: str) -> str:
    """Resolve THE single workspace under *base*, moving nothing.

    Resolution order (zero-migration by design: pig/grok/codex bucket their
    conversation history by the absolute cwd, so renaming the directory would
    silently drop --continue/resume history):
      1. marker file ``.workspace`` + existing dir  → use it
      2. exactly one legacy user dir                → adopt it + write marker
      3. several legacy dirs                        → newest mtime, warn (the
         rest stay for the existing TTL cleaner)
      4. none                                       → create ``main`` + marker

    Raises ValueError on a malformed/escaping marker so a tampered marker can
    never redirect HOME/cwd outside session_base_dir.
    """
    os.makedirs(base, mode=0o700, exist_ok=True)
    try:
        bst = os.lstat(base)
        if (bst.st_mode & 0o777) != 0o700:
            os.chmod(base, 0o700)
    except OSError as e:
        logger.warning("Failed to chmod workspace base %s: %s", base, e)
    marker = os.path.join(base, _WORKSPACE_MARKER)

    try:
        mst = os.lstat(marker)
    except FileNotFoundError:
        mst = None
    except OSError:
        raise ValueError("cannot stat workspace marker")
    if mst is not None:
        if stat.S_ISLNK(mst.st_mode) or not stat.S_ISREG(mst.st_mode):
            raise ValueError("workspace marker is not a regular file")
        with open(marker, "r", encoding="utf-8") as f:
            name = f.read(4097).strip()
        if not _workspace_name_valid(name):
            raise ValueError("invalid workspace marker content")
        path = os.path.join(base, name)
        try:
            dst = os.lstat(path)
        except OSError:
            raise ValueError("workspace marker target is missing")
        if not stat.S_ISDIR(dst.st_mode):
            raise ValueError("workspace marker target is not a directory")
        try:
            if (dst.st_mode & 0o777) != 0o700:
                os.chmod(path, 0o700)
        except OSError as e:
            logger.warning("Failed to chmod workspace dir %s: %s", path, e)
        return path

    candidates: list = []
    for entry in os.listdir(base):
        if entry.startswith("."):
            continue
        cand = os.path.join(base, entry)
        try:
            cst = os.lstat(cand)
        except OSError:
            continue
        if stat.S_ISDIR(cst.st_mode):
            candidates.append((cst.st_mtime, entry))
    if candidates:
        candidates.sort(key=lambda item: item[0], reverse=True)
        name = candidates[0][1]
        if len(candidates) > 1:
            logger.warning(
                "Multiple historical session directories under %s; using %s "
                "and leaving the rest (%s) to TTL cleanup",
                base, name, ", ".join(n for _m, n in candidates[1:]),
            )
    else:
        name = "main"
    path = os.path.join(base, name)
    try:
        pst = os.lstat(path)
    except FileNotFoundError:
        os.makedirs(path, mode=0o700, exist_ok=True)
        pst = os.lstat(path)
    if not stat.S_ISDIR(pst.st_mode):
        raise ValueError("workspace target is not a directory")
    try:
        if (pst.st_mode & 0o777) != 0o700:
            os.chmod(path, 0o700)
    except OSError as e:
        logger.warning("Failed to chmod workspace dir %s: %s", path, e)
    _write_workspace_marker(base, name)
    return path


def get_session_dir() -> str:
    """Get the single (process-wide) session workspace path."""
    return resolve_workspace_dir(config.session_base_dir)


def get_dsh_state_dir() -> str:
    """Return the root directory for bridge-private dsh state (outside session_base_dir)."""
    if hasattr(config, "dsh_state_dir") and config.dsh_state_dir:
        return config.dsh_state_dir
    sess_base = config.session_base_dir
    parent = os.path.dirname(os.path.abspath(sess_base))
    return os.path.join(parent, "dsh_state")


def ensure_session_dir() -> str:
    """Ensure the single session workspace exists with mode 0700."""
    return get_session_dir()


def _workspace_child_names(base: str) -> list:
    """Non-hidden direct child names of *base* (marker files start with '.')."""
    try:
        return [n for n in os.listdir(base) if not n.startswith(".")]
    except OSError:
        return []


def get_dsh_private_dir() -> str:
    """Resolve THE bridge-private dsh directory (outside session_base_dir).

    Same resolution rule as the session workspace, applied to dsh_state_dir and
    kept as an independent marker so neither base can drift the other.
    """
    return resolve_workspace_dir(get_dsh_state_dir())


def path_is_under(path: str, root: str) -> bool:
    """True if path is the same as root or a realpath child of root."""
    try:
        real = os.path.realpath(path)
        root_real = os.path.realpath(root)
    except OSError:
        return False
    if real == root_real:
        return True
    prefix = root_real if root_real.endswith(os.sep) else root_real + os.sep
    return real.startswith(prefix)


# Maximum number of user-configured --add-dir roots per user session
MAX_ADD_DIRS = 16

# Bridge-internal credentials, session state, and persona/config files that must
# never be sent back to WeChat as outbound artifacts even when they sit under
# session_dir or an approved --add-dir root.
_SENSITIVE_ARTIFACT_FILE_NAMES = frozenset({
    "prefs.json",
    "prefs.json.tmp",
    "auth.json",
    "antigravity-oauth-token",
    ".codex_thread_id",
    "dsh_session_id",
    ".dsh_session_id",
    "dsh_memory.json",
    "dsh_memory.jsonl",
    ".dsh_memory.json",
    ".dsh_memory.jsonl",
    "grok_persona.txt",
    "pig_persona.txt",
    "models.json",
    "runtime_prompt.txt",
    "gemini.md",
    "agents.md",
    "agents.override.md",
    "claude.md",
    ".credentials.yaml",
    "credentials.json",
    "settings.json",
    "ilink_state.json",
    ".env",
})
_SENSITIVE_ARTIFACT_PREFIXES = (
    ".initialized",
    ".auth.json",
    ".tmp_sid_",
    ".tmp_mem_",
    "prefs.json",
    "auth.json",
    "credentials",
    "antigravity-oauth-token",
    "dsh_session_id",
    "dsh_memory",
    "grok_persona",
    "pig_persona",
    "models.json",
    "runtime_prompt",
    "gemini.md",
    "agents.md",
    "agents.override.md",
    "claude.md",
    "settings.json",
    "ilink_state.json",
    "id_rsa",
    "id_ed25519",
)
_SENSITIVE_ARTIFACT_DIR_NAMES = frozenset({
    ".grok",
    ".codex",
    ".dsh",
    ".pig",
    ".pi",
    ".git",
    ".ssh",
    ".gnupg",
    "__pycache__",
})


def _host_home() -> str:
    """Bridge process home (machine-wide), not a per-user session HOME.

    Same resolution as ``grok._host_grok_dir`` / ``codex._host_codex_dir`` —
    kept here (no import) to avoid a module cycle.
    """
    return os.environ.get("WECHATBRIDGE_HOST_HOME") or os.path.expanduser("~")


def _iter_live_magpie_keys() -> list:
    """Distinct live Magpie API key strings (config + env), empty filtered out.

    Same resolution order the pig runner uses to inject the key into the
    child process environment — the sources scanned for leak detection must
    cover every value that could be injected.
    """
    keys = []
    for k in (
        getattr(config, "magpie_api_key", "") or "",
        os.environ.get("WECHATBRIDGE_MAGPIE_API_KEY", "") or "",
        os.environ.get("MAGPIE_API_KEY", "") or "",
    ):
        k = k.strip()
        if k and k not in keys:
            keys.append(k)
    return keys


def _live_secret_in_bytes(data: bytes) -> bool:
    """True if *data* contains any live Magpie API key verbatim."""
    if not data:
        return False
    for k in _iter_live_magpie_keys():
        if len(k) >= 8 and k.encode("utf-8") in data:
            return True
    return False


def _live_key_in_path_names(path: str) -> bool:
    """True if the basename or any path segment of *path* contains a live key."""
    if not path:
        return False
    for part in str(path).replace("\\", "/").split("/"):
        if part and _live_secret_in_bytes(part.encode("utf-8", "replace")):
            return True
    return False


def _redact_live_key(text: str) -> str:
    """Replace every live Magpie API key in *text* with ``[REDACTED]``.

    Shared by user-facing notices and log lines: unlike pig.py's local
    ``_redact_key`` (config > env resolution order), this scans every live
    key source at once so no resolution-order gap can leak a key.
    """
    if not text:
        return text
    for k in _iter_live_magpie_keys():
        if len(k) >= 8:
            text = text.replace(k, "[REDACTED]")
    return text


# 1 MiB single reusable buffer; readinto + bytearray.find keeps the scan at a
# fixed ~1 MiB heap regardless of artifact size (vs repeated tail+chunk copies).
_KEY_SCAN_CHUNK = 1024 * 1024


def _file_contains_live_key(path: str, max_bytes: int) -> bool | None:
    """Tri-state live-key scan: True = key found, False = scanned clean,
    None = the file could not be read (``OSError``, e.g. EMFILE).

    Distinguishing "confirmed clean" (False) from "read failed" (None) is
    essential: the caller only promotes a clean fingerprint to
    ``_LIVE_KEY_CLEAN_CACHE`` on False, so a transient read failure can never
    poison the cache into declaring an unreadable artifact clean.

    Streamed in chunks so very large artifacts (up to the outbound send cap)
    are still scanned. A straddling key at a chunk boundary is caught via an
    overlap window sized to the longest key. Uses one preallocated
    ``bytearray`` + ``readinto`` + in-place ``find`` so a 100 MiB artifact never
    allocates a second full-size copy; only the trailing ``overlap`` bytes are
    copied forward between iterations.
    """
    keys = [k.encode("utf-8") for k in _iter_live_magpie_keys() if len(k) >= 8]
    if not keys:
        return False
    overlap = max(len(k) for k in keys) - 1
    buf = bytearray(overlap + _KEY_SCAN_CHUNK)
    mv = memoryview(buf)
    tail_len = 0
    read_total = 0
    try:
        with open(path, "rb") as f:
            while read_total < max_bytes:
                step = min(_KEY_SCAN_CHUNK, max_bytes - read_total)
                n = f.readinto(mv[tail_len:tail_len + step])
                if not n:
                    break
                read_total += n
                valid_len = tail_len + n
                for k in keys:
                    if buf.find(k, 0, valid_len) != -1:
                        return True
                if overlap and valid_len > overlap:
                    buf[:overlap] = mv[valid_len - overlap:valid_len]
                    tail_len = overlap
                else:
                    tail_len = valid_len if valid_len <= overlap else 0
    except OSError:
        return None  # read failed — never cache this as "clean"
    finally:
        mv.release()
    return False


# Coarse-clock guard: tmpfs CLOCK_REALTIME_COARSE ticks at 1-4 ms; 20 ms is
# safely beyond one tick, so a file modified within 20 ms is never cached.
_COARSE_CLOCK_GUARD_NS = 20_000_000
_CRED_FILE_CACHE_MAX = 128
_LIVE_KEY_CLEAN_CACHE_MAX = 64
_CAND_CRED_CLEAN_CACHE_MAX = 128
_CRED_CACHE_LOCK = threading.Lock()
# sf_path -> ((dev, ino, mtime_ns, ctime_ns, size), secret_bytes)
_CRED_FILE_CACHE = OrderedDict()  # sf_path -> (sig, secret_bytes)
# (candidate_real, dev, ino, mtime_ns, ctime_ns, size, key_scan_cap, keys_sha)
_LIVE_KEY_CLEAN_CACHE = OrderedDict()  # clean live-key fingerprints
# (candidate_real, dev, ino, mtime_ns, ctime_ns, size, cred_set_digest)
_CAND_CRED_CLEAN_CACHE = OrderedDict()  # clean candidate fingerprints


def _stat_sig(st: os.stat_result) -> tuple:
    """Identity+content-change signature used by all three caches."""
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)


def _is_cache_safe_age(scan_start_ns: int, st: os.stat_result) -> bool:
    """True only when the file is old enough to outlive coarse-clock ticks."""
    return (scan_start_ns - max(st.st_mtime_ns, st.st_ctime_ns)) >= _COARSE_CLOCK_GUARD_NS


def _ordered_cache_get(cache, key, max_entries):
    """Return (hit, value) under the lock; promote on hit."""
    with _CRED_CACHE_LOCK:
        if key in cache:
            cache.move_to_end(key)
            return True, cache[key]
    return False, None


def _ordered_cache_put(cache, key, value, max_entries):
    with _CRED_CACHE_LOCK:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > max_entries:
            cache.popitem(last=False)


def _existing_dsh_session_id_paths() -> list:
    """Read-only discovery of dsh_session_id paths under the private dsh root.

    Unlike ``get_dsh_private_dir()`` this never calls ``resolve_workspace_dir``
    (which does ``os.makedirs``/``chmod`` and writes ``.workspace``) — a
    read-only sensitive-content check must not create or mutate directories.
    Covers the marker-selected workspace (when present) plus every non-hidden
    direct child, so the set is never narrower than the original single
    ``get_dsh_private_dir()/dsh_session_id`` path.
    """
    try:
        base = get_dsh_state_dir()
    except Exception:
        return []
    out: list = []
    seen: set = set()

    def _add(path: str) -> None:
        if path not in seen:
            seen.add(path)
            out.append(path)

    try:
        if not os.path.isdir(base):
            return []
    except OSError:
        return []
    # Marker-selected workspace (resolve_workspace_dir's primary source).
    marker = os.path.join(base, _WORKSPACE_MARKER)
    try:
        with open(marker, "r", encoding="utf-8") as f:
            name = f.read(4097).strip()
        if _workspace_name_valid(name):
            cand = os.path.join(base, name)
            if stat.S_ISDIR(os.lstat(cand).st_mode):
                _add(os.path.join(cand, "dsh_session_id"))
    except (OSError, ValueError):
        pass
    # Plus every non-hidden direct child directory (legacy/no-marker layouts).
    try:
        for entry in os.listdir(base):
            if entry.startswith("."):
                continue
            cand = os.path.join(base, entry)
            try:
                if stat.S_ISDIR(os.lstat(cand).st_mode):
                    _add(os.path.join(cand, "dsh_session_id"))
            except OSError:
                continue
    except OSError:
        pass
    return out


def _matches_session_secret_content(candidate_real: str, sess_real: str) -> bool:
    """Return True if *candidate_real* contains the raw bytes of any session
    credential / state file (defending against copy/rename to an innocent filename
    such as ``token.copy`` or ``scratch/out.txt``).

    The host dsh ``.credentials.yaml`` and host grok/codex ``auth.json`` are
    checked even when *sess_real* is empty/missing: those child processes run
    with the machine-wide host home (``WECHATBRIDGE_HOST_HOME`` or ``~``),
    same UID as the bridge, and can copy those files under innocent names.

    Per-session files are only consulted when *sess_real* is non-empty:
    joining onto an empty base yields relative paths (``AGENTS.md``,
    ``prefs.json``, …) that ``os.path.exists`` resolves against the bridge
    process CWD, which could match unrelated files.

    Inherent boundary: the whole-file copy check only blocks verbatim
    copies, renames, or splices within the 256KiB candidate budget. The
    live Magpie key check is separate and unbounded up to the outbound
    send cap (streamed with chunk overlap), and also applies to the
    candidate's file name/path segments. Encoded/transformed variants of
    any secret are out of scope by design.
    """
    # A live Magpie key embedded in the artifact *file name* (or any path
    # segment) is an outbound leak on its own — the basename travels inside
    # the file_item payload and inside user-facing failure notices.
    if _live_key_in_path_names(candidate_real):
        return True

    scan_start_ns = time.time_ns()
    try:
        st = os.lstat(candidate_real)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
            return False
    except OSError:
        return False
    cand_sig = _stat_sig(st)
    cache_safe = _is_cache_safe_age(scan_start_ns, st)

    # In-memory env-key byte scan: under User=root the model can run
    # ``echo $MAGPIE_API_KEY > out.txt`` — a candidate file containing the
    # live key verbatim must be blocked even though the key never sits in
    # a credential file on disk. Unlike the whole-file copy check below,
    # this is NOT bounded by the 256KiB budget: artifacts up to the
    # outbound send cap (~100MiB) are scanned in chunks with an overlap
    # window so a key at a chunk boundary cannot slip through.
    key_scan_cap = max(int(getattr(config, "max_outbound_file_bytes", 0) or 0), 1)
    keys = [k.encode("utf-8") for k in _iter_live_magpie_keys() if len(k) >= 8]
    keys_sha = hashlib.sha256(b"\x00".join(sorted(keys))).digest()
    # NOTE: a live-key clean result (fresh scan OR cache hit) never short-
    # circuits the credential comparison below — that is the 26-path scan.
    if st.st_size <= key_scan_cap:
        lk_key = (candidate_real, *cand_sig, key_scan_cap, keys_sha)
        if cache_safe:
            hit, _ = _ordered_cache_get(
                _LIVE_KEY_CLEAN_CACHE, lk_key, _LIVE_KEY_CLEAN_CACHE_MAX
            )
            if hit:
                # Cache only marks the live-key scan as clean; skip re-scan.
                # The credential / session-state comparison below MUST still
                # run — an early return here would bypass the 26-path credential
                # scan for a cached-clean artifact (e.g. auth.json content
                # copied under an innocent name).
                pass
            else:
                # Disk I/O / hash scan always runs OUTSIDE the cache lock.
                lk_dirty = _file_contains_live_key(candidate_real, key_scan_cap)
                if lk_dirty is True:
                    return True
                if lk_dirty is False and cache_safe:
                    # Only a *confirmed* full read (not an OSError) may be
                    # cached as clean. Verify stat identity again after read.
                    try:
                        st2 = os.lstat(candidate_real)
                        if _stat_sig(st2) == cand_sig:
                            _ordered_cache_put(
                                _LIVE_KEY_CLEAN_CACHE, lk_key, True,
                                _LIVE_KEY_CLEAN_CACHE_MAX,
                            )
                    except OSError:
                        pass
        else:
            # Not cache-safe: still scan, but never write the clean cache.
            if _file_contains_live_key(candidate_real, key_scan_cap) is True:
                return True

    if st.st_size > 256 * 1024:
        # Whole-file verbatim copy check keeps its historical 256KiB budget.
        return False

    secret_files = []
    if sess_real:
        secret_files += [
            os.path.join(sess_real, ".gemini", "antigravity-cli", "antigravity-oauth-token"),
            os.path.join(sess_real, ".gemini", "antigravity-oauth-token"),
            os.path.join(sess_real, ".grok", "auth.json"),
            os.path.join(sess_real, ".codex", "auth.json"),
            os.path.join(sess_real, "prefs.json"),
            os.path.join(sess_real, ".codex_thread_id"),
            os.path.join(sess_real, "grok_persona.txt"),
            os.path.join(sess_real, "pig_persona.txt"),
            os.path.join(sess_real, ".pig", "agent", "auth.json"),
            os.path.join(sess_real, ".pig", "agent", "models.json"),
            os.path.join(sess_real, ".pig", "agent", "settings.json"),
            os.path.join(sess_real, ".pig", "agent", "runtime_prompt.txt"),
            os.path.join(sess_real, ".gemini", "GEMINI.md"),
            os.path.join(sess_real, "GEMINI.md"),
            os.path.join(sess_real, "AGENTS.md"),
        ]
        # Real dsh persistent session id lives under the bridge-private dsh
        # state root (outside child cwd, see get_dsh_private_dir). Read-only
        # discovery avoids resolve_workspace_dir's mkdir/chmod side effects.
        secret_files.extend(_existing_dsh_session_id_paths())
    # Machine-wide host credentials — independent of session dir: the dsh
    # child reads the host DSH_HOME, and grok/codex children read the host
    # ~/.grok / ~/.codex (same UID as the bridge).
    host_home = _host_home()
    secret_files.append(os.path.join(host_dsh_home(), ".credentials.yaml"))
    secret_files.append(os.path.join(host_home, ".grok", "auth.json"))
    secret_files.append(os.path.join(host_home, ".codex", "auth.json"))
    # Host agy OAuth token (agy.py copies it from this exact path into each
    # per-user session; a verbatim host copy under an innocent name must
    # still be blocked even when the session copy never got created).
    # agy.py resolves the source via os.path.expanduser("~") (HOME-based),
    # which differs from host_home when WECHATBRIDGE_HOST_HOME is overridden
    # — so cover BOTH roots, deduplicated, regardless of which env var is set.
    token_roots = [host_home]
    env_home = os.path.expanduser("~")
    if env_home and env_home not in token_roots:
        token_roots.append(env_home)
    for token_root in token_roots:
        secret_files.append(
            os.path.join(
                token_root, ".gemini", "antigravity-cli", "antigravity-oauth-token"
            )
        )
        # Host pig/pi credentials live at ~/.pig/agent/auth.json (native pig)
        # and ~/.pi/agent/auth.json (PIG_USE_PI_DIRS=1 wrapped builds); both
        # are covered under the same dual-root scan as the agy token above.
        secret_files.append(os.path.join(token_root, ".pig", "agent", "auth.json"))
        secret_files.append(os.path.join(token_root, ".pi", "agent", "auth.json"))
    # Resolve the ACTUAL existing credential set and its content digest. Any
    # host/session credential rotation, addition or removal changes this digest
    # and invalidates the whole-file clean cache immediately. All stat/read and
    # sha256 work happens OUTSIDE the cache lock.
    sf_sig_list: list = []
    sf_read: list = []
    for sf in secret_files:
        try:
            ss = os.stat(sf)
        except OSError:
            continue
        if not stat.S_ISREG(ss.st_mode) or ss.st_size <= 0:
            continue
        sf_sig_list.append((sf, *_stat_sig(ss)))
        sf_read.append((sf, ss))
    if not sf_sig_list:
        return False
    cred_set_digest = hashlib.sha256(
        repr(sorted(sf_sig_list)).encode("utf-8", "replace")
    ).digest()

    csc_key = (candidate_real, *cand_sig, cred_set_digest)
    if cache_safe:
        hit, _ = _ordered_cache_get(
            _CAND_CRED_CLEAN_CACHE, csc_key, _CAND_CRED_CLEAN_CACHE_MAX
        )
        if hit:
            return False

    # Read/refresh credential bytes with a bounded per-file memory cache. Only
    # the OrderedDict mutation is under the lock; disk I/O is outside it.
    cred_read_failed = False

    def _secret_bytes(sf: str, ss: os.stat_result) -> bytes:
        nonlocal cred_read_failed
        sig = _stat_sig(ss)
        hit, val = _ordered_cache_get(_CRED_FILE_CACHE, sf, _CRED_FILE_CACHE_MAX)
        age_ok = _is_cache_safe_age(scan_start_ns, ss)
        if hit and val[0] == sig and age_ok:
            return val[1]
        try:
            with open(sf, "rb") as f:
                data = f.read(65536).strip()
                # Only cache bytes that actually came from the expected inode.
                # A failed read (OSError, e.g. EMFILE) returns b"" immediately
                # and MUST NOT be promoted to a cached "empty secret" — that
                # would make a transient failure look permanently clean.
                if age_ok and _stat_sig(os.fstat(f.fileno())) == sig:
                    _ordered_cache_put(
                        _CRED_FILE_CACHE, sf, (sig, data), _CRED_FILE_CACHE_MAX
                    )
                return data
        except OSError:
            cred_read_failed = True  # a credential file was unreadable this pass
            return b""  # never cache a read failure

    cand_bytes: bytes | None = None
    for sf, ss in sf_read:
        secret_data = _secret_bytes(sf, ss)
        if len(secret_data) < 6:
            continue
        if cand_bytes is None:
            try:
                with open(candidate_real, "rb") as cf:
                    cand_bytes = cf.read(256 * 1024)
            except OSError:
                # Candidate read failed — we cannot prove it clean; bail out
                # without writing any clean cache below.
                return False
        if secret_data in cand_bytes:
            return True

    if cache_safe and not cred_read_failed:
        try:
            st2 = os.lstat(candidate_real)
            if _stat_sig(st2) == cand_sig:
                _ordered_cache_put(
                    _CAND_CRED_CLEAN_CACHE, csc_key, True,
                    _CAND_CRED_CLEAN_CACHE_MAX,
                )
        except OSError:
            pass
    return False


def is_sensitive_artifact_path(path: str, session_dir: str) -> bool:
    """Return True if *path* points to a credential, internal state, or hidden
    runtime metadata file that must never be sent back as a user artifact.

    Under ``session_dir/.gemini``, only ``.gemini/antigravity-cli/scratch/`` is
    permitted as an artifact source; everything else under ``.gemini`` (e.g.
    ``antigravity-oauth-token``, ``GEMINI.md``, ``brain/``, ``settings.json``)
    is rejected. All dot-files and dot-directories (except the ``.gemini`` path
    leading to ``scratch/``) and renamed/copied session credentials are blocked.
    """
    try:
        real = os.path.realpath(path)
    except OSError:
        return True
    base = os.path.basename(real)
    base_lower = base.lower()
    if base.startswith("."):
        return True
    if base_lower in _SENSITIVE_ARTIFACT_FILE_NAMES:
        return True
    if base_lower.startswith(_SENSITIVE_ARTIFACT_PREFIXES):
        return True

    norm_parts = os.path.normpath(real).split(os.sep)
    if any(part in _SENSITIVE_ARTIFACT_DIR_NAMES for part in norm_parts[:-1]):
        return True

    sess_real = ""
    if session_dir:
        try:
            sess_real = os.path.realpath(session_dir)
        except OSError:
            sess_real = ""

    if sess_real and path_is_under(real, sess_real):
        rel = os.path.relpath(real, sess_real)
        rel_parts = rel.split(os.sep)
        if rel_parts and rel_parts[0] == ".gemini":
            scratch_root = os.path.join(sess_real, ".gemini", "antigravity-cli", "scratch")
            if not path_is_under(real, scratch_root):
                return True
            scratch_rel_parts = os.path.relpath(real, scratch_root).split(os.sep)
            if any(p.startswith(".") or p in _SENSITIVE_ARTIFACT_DIR_NAMES for p in scratch_rel_parts):
                return True
        else:
            if any(p.startswith(".") or p in _SENSITIVE_ARTIFACT_DIR_NAMES for p in rel_parts[:-1]):
                return True
    else:
        # Outside session_dir (e.g. an /add-dir root under .wt or ~/.local):
        # only the explicit sensitive dir names above apply — the authorized
        # root itself may legitimately live under a dot-dir ancestor
        # (worktrees, XDG data dirs), which must not block its contents.
        # ``.gemini`` is the single exception: the bridge's agy OAuth tree
        # (~/.gemini/antigravity-cli/…) is sensitive wherever it appears,
        # so a .gemini ancestor outside the session is still blocked.
        if any(p == ".gemini" for p in norm_parts[:-1]):
            return True

    if _matches_session_secret_content(real, sess_real):
        return True
    return False


# ---------------------------------------------------------------------------
# Bounded session_dir snapshot + fallback artifact collection
#
# Shared by codex / agy / dsh runners: some CLIs write real deliverables via
# shell without emitting a file link in stdout. A bounded before/after
# snapshot of the *per-user session dir* recovers them safely.
#
# Safety contract (never relax):
#   - only the single-user ``session_dir`` is ever a scan root; the shared
#     multi-user ``config.agy_scratch_dir`` is NEVER scanned (cross-user leak);
#   - internal metadata dirs are never descended, and every candidate must
#     pass ``is_sensitive_artifact_path`` (which itself blocks every dotfile
#     and every dot-dir except the per-user ``.gemini/antigravity-cli/scratch``
#     artifact region);
#   - every candidate must be a regular file with ``st_nlink == 1`` whose
#     ``realpath`` stays inside ``session_dir`` and matches the caller's
#     extension whitelist.
# ---------------------------------------------------------------------------

# Directories never descended during artifact fallback snapshots. Hidden dirs
# are walked (the per-user ``.gemini/antigravity-cli/scratch`` region is a
# legitimate artifact source) but ``is_sensitive_artifact_path`` downstream
# rejects anything they contain outside that one exception.
_SNAPSHOT_SKIP_DIR_NAMES = frozenset({
    ".codex", ".pig", ".pi", ".git", "__pycache__", "node_modules",
    "venv", ".venv", "cache", ".cache",
})

# Bridge-private top-level files inside a per-user session dir that must never
# be returned as artifacts even when they carry a whitelisted extension.
_SNAPSHOT_EXCLUDE_TOP_LEVEL_NAMES = frozenset({
    "prefs.json",
    "dsh_memory.jsonl",
    "pig_persona.txt",
})

# Extension whitelist for session_dir snapshot-fallback artifacts: user
# deliverables only (documents / images / archives / markup), no scripts or
# configs. Hard-coded — do not make configurable.
ARTIFACT_FALLBACK_EXTENSIONS = frozenset({
    ".pdf", ".docx", ".xlsx", ".pptx", ".csv",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg",
    ".zip", ".html",
})


def _snapshot_regular_files(roots: list) -> dict:
    """Snapshot regular files (path, mtime) under allowed roots for fallback scan.

    Enforces limits: <=200 files, <=50 directories, <=2 seconds. Returns empty
    dict if any limit is exceeded (never partial results); the abort is logged
    at WARNING level (limit kind + dir only, no file names / contents) so a
    skipped turn of artifacts is never completely silent.

    Snapshot keys are ``os.path.realpath``-normalized so before/after keys agree
    across symlinked parents. Traversal is fd-anchored on POSIX (``O_DIRECTORY |
    O_NOFOLLOW`` + ``os.scandir(fd)`` + ``os.stat(name, dir_fd=fd)``) so a
    symlink swapped in at any point is refused — never followed. On platforms
    without dir_fd support it falls back to a path walk retaining the
    ``path_is_under`` guard.
    """
    snap = {}
    t_start = time.monotonic()
    file_count = 0
    dir_count = 0
    _MAX_FILES = 200
    _MAX_DIRS = 50
    _MAX_SCAN_TIME = 2.0
    real_roots = []
    for root in roots:
        try:
            real_root = os.path.realpath(root)
        except OSError:
            continue
        if real_root and real_root not in real_roots:
            real_roots.append(real_root)

    def _log_safe(s: str) -> str:
        return "".join(
            ch if (ord(ch) >= 0x20 and ord(ch) != 0x7F) else "?" for ch in s
        )

    def _abort(kind: str, root: str, dirpath: str):
        logger.warning(
            "Session fallback snapshot aborted: %s limit exceeded "
            "(root=%s, dir=%s); artifacts this turn are not collected",
            kind, _log_safe(root), _log_safe(dirpath),
        )
        return {}

    # fd-anchored traversal on platforms where scandir takes an fd and stat
    # takes dir_fd (Linux). Any symlink component — including one swapped in
    # mid-walk — is refused via O_NOFOLLOW (ELOOP/OSError -> skip).
    _FD_ANCHORED = (
        hasattr(os, "supports_dir_fd")
        and os.stat in os.supports_dir_fd
        and hasattr(os, "supports_fd")
        and os.scandir in os.supports_fd
        and hasattr(os, "O_DIRECTORY")
    )

    def _gemini_scratch_fd(root_fd: int) -> int | None:
        """Open .gemini/antigravity-cli/scratch from root_fd,逐级 O_NOFOLLOW."""
        cur = root_fd
        opened: list[int] = []
        result_fd: int | None = None
        try:
            for comp in (".gemini", "antigravity-cli", "scratch"):
                try:
                    nxt = os.open(
                        comp,
                        os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
                        dir_fd=cur,
                    )
                except OSError:
                    return None
                opened.append(nxt)
                cur = nxt
            result_fd = cur  # caller owns this fd; never close it here
            return result_fd
        finally:
            # Close every fd we opened EXCEPT the successfully returned scratch
            # fd. On any early failure result_fd is still None, so all opened
            # descriptors are closed — no leak on the .gemini-only / partial
            # chain paths.
            for fd in opened:
                if fd == result_fd:
                    continue
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _walk_fd(root: str) -> bool:
        """Return True on budget abort (already logged)."""
        nonlocal file_count, dir_count
        try:
            root_fd = os.open(
                root,
                os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
            )
        except OSError:
            return False
        # stack of (dir_fd, display_path); every fd owned by this walker
        stack = [(root_fd, root, True)]
        owned = [root_fd]
        abort = False
        try:
            while stack:
                dfd, dpath, is_root = stack.pop()
                if not is_root:
                    dir_count += 1
                    if dir_count > _MAX_DIRS:
                        _abort("directory-count", root, dpath); abort = True; break
                    if time.monotonic() - t_start > _MAX_SCAN_TIME:
                        _abort("scan-time", root, dpath); abort = True; break
                # .gemini at top level: only the scratch whitelist chain.
                try:
                    with os.scandir(dfd) as it:
                        entries = list(it)
                except OSError:
                    continue  # unreadable directory — skip, never escape the walker
                for entry in entries:
                    name = entry.name
                    # symlinks: entry.is_symlink uses d_type, 0 extra syscall.
                    try:
                        if entry.is_symlink():
                            continue
                    except OSError:
                        continue
                    full = os.path.join(dpath, name)
                    if is_root and name == ".gemini":
                        # Whitelist chain: .gemini/antigravity-cli/scratch ONLY.
                        scratch_fd = _gemini_scratch_fd(dfd)
                        if scratch_fd is None:
                            continue
                        owned.append(scratch_fd)
                        stack.append((scratch_fd, os.path.join(full, "antigravity-cli", "scratch"), False))
                        continue
                    if name in _SNAPSHOT_SKIP_DIR_NAMES or name in _SENSITIVE_ARTIFACT_DIR_NAMES:
                        continue
                    if name.startswith("."):
                        # hidden dirs are not artifact sources; the only allowed
                        # hidden chain is the top-level .gemini handled above.
                        continue
                    try:
                        est = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISDIR(est.st_mode):
                        try:
                            child_fd = os.open(
                                name,
                                os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
                                dir_fd=dfd,
                            )
                        except OSError:
                            continue  # swapped to symlink / gone -> skip
                        owned.append(child_fd)
                        stack.append((child_fd, full, False))
                    elif stat.S_ISREG(est.st_mode):
                        file_count += 1
                        if file_count > _MAX_FILES:
                            _abort("file-count", root, dpath); abort = True; break
                        snap[os.path.realpath(full)] = est.st_mtime
                if abort:
                    break
        finally:
            for fd in owned:
                try:
                    os.close(fd)
                except OSError:
                    pass
        return abort

    def _walk_path(root: str) -> bool:
        """Non-POSIX fallback: old os.walk path walk with path_is_under guard."""
        nonlocal file_count, dir_count
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = [
                d for d in dirnames if d not in _SNAPSHOT_SKIP_DIR_NAMES
            ]
            parts = os.path.normpath(dirpath).split(os.sep)
            if any(p in _SENSITIVE_ARTIFACT_DIR_NAMES for p in parts):
                dirnames[:] = []
                continue
            dir_count += 1
            if dir_count > _MAX_DIRS:
                _abort("directory-count", root, dirpath)
                return True  # _abort returns {}; caller checks `if aborted`
            if time.monotonic() - t_start > _MAX_SCAN_TIME:
                _abort("scan-time", root, dirpath)
                return True
            for fn in filenames:
                file_count += 1
                if file_count > _MAX_FILES:
                    _abort("file-count", root, dirpath)
                    return True
                fp = os.path.join(dirpath, fn)
                try:
                    if not os.path.isfile(fp) or os.path.islink(fp):
                        continue
                    if not any(path_is_under(fp, r) for r in real_roots):
                        continue
                    snap[os.path.realpath(fp)] = os.path.getmtime(fp)
                except OSError:
                    continue
        return False

    for root in real_roots:
        if not os.path.isdir(root):
            continue
        aborted = _walk_fd(root) if _FD_ANCHORED else _walk_path(root)
        if aborted:
            return {}
    return snap


def collect_session_fallback_artifacts(
    session_dir: str,
    snapshot_before: dict,
    t0: float,
    ext_whitelist=None,
) -> list:
    """Scan *session_dir* for files created or overwritten during this turn.

    ``snapshot_before`` must come from ``_snapshot_regular_files([session_dir])``
    taken before the subprocess ran; ``t0`` is the turn's wall-clock start.
    Returns ``(name, realpath)`` tuples for files that are new since the
    snapshot or whose mtime advanced.

    ``ext_whitelist`` is a frozenset of lowercase extensions (e.g.
    ``ARTIFACT_FALLBACK_EXTENSIONS``); ``None`` accepts any extension (codex
    legacy behaviour — send-side filtering still applies).

    Callers must only invoke this after the subprocess exited successfully
    (returncode 0, not timed out, not failed). Never scan on failure and never
    pass any shared/global directory as *session_dir*.
    """
    try:
        sess_real = os.path.realpath(session_dir)
    except OSError:
        return []
    if not sess_real or not os.path.isdir(sess_real):
        return []
    fallback = []
    for fp, fmtime in _snapshot_regular_files([sess_real]).items():
        prev = snapshot_before.get(fp)
        if prev is None:
            # Mirror codex's freshness tolerance: only count as "new" when the
            # mtime is not clearly older than the turn start (mtime granularity
            # may lag ``time.time()`` slightly on some filesystems).
            if fmtime < t0 - 2.0:
                continue
        elif fmtime <= prev:
            continue
        if ext_whitelist is not None:
            if os.path.splitext(fp)[1].lower() not in ext_whitelist:
                continue
        name = os.path.basename(fp)
        try:
            real = os.path.realpath(fp)
        except (OSError, ValueError):
            continue
        # realpath must stay inside session_dir (no symlink/hardlink escape)
        if not path_is_under(real, sess_real) or real == sess_real:
            continue
        try:
            st = os.stat(real)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            continue
        if os.path.dirname(real) == sess_real and name in _SNAPSHOT_EXCLUDE_TOP_LEVEL_NAMES:
            continue
        if is_sensitive_artifact_path(real, sess_real):
            continue
        fallback.append((name, real))
    return fallback


def merge_artifact_groups(*groups) -> list:
    """Dedupe (name, path) tuples by realpath, preserve first-seen order."""
    merged = []
    seen = set()
    for group in groups:
        for item in group or []:
            if not isinstance(item, (tuple, list)) or len(item) != 2:
                continue
            name, path = item
            try:
                key = os.path.realpath(path)
            except OSError:
                key = path
            if key in seen:
                continue
            seen.add(key)
            merged.append((name, path))
    return merged


_AT_TOKEN_RE = re.compile(r"@([^\s@。，！？；、：”’'\"）)\]\}>》」』〉…]+)")
_AT_TRAILING_PUNCT = ".,!?;:)>]}'\""


def _sanitize_prompt_at_paths(
    prompt: str,
    session_dir: str,
    extra_roots: list[str] | None = None,
) -> str:
    """Replace @<path> mentions pointing outside session_dir (and extra_roots)
    or referencing sensitive session files with [blocked-path].

    Recognizes @ tokens (ASCII, CJK, URL-encoded %2f/%2e, relative ./ and ../,
    ~/ and file://, subpaths with /, and bare filenames that resolve to sensitive
    files or escaping symlinks/hardlinks).
    """
    if not prompt:
        return ""

    allowed_roots = [session_dir]
    if extra_roots:
        allowed_roots.extend(r for r in extra_roots if r)

    def _replace(m: re.Match) -> str:
        raw_token = m.group(1)
        clean_token = raw_token.rstrip(_AT_TRAILING_PUNCT)
        trailing_punct = raw_token[len(clean_token):]

        candidate = unquote(clean_token).replace("\\", "/")
        is_candidate = (
            candidate.startswith(("/", "./", "../", "~/", "."))
            or candidate == "~"
            or "://" in candidate
            or candidate.startswith("file:")
            or "/" in candidate
        )
        if not is_candidate:
            # Bare @token without slash: block if it targets a sensitive file
            # or an existing symlink/hardlink in session_dir that escapes
            if session_dir and candidate:
                local_cand = os.path.join(session_dir, candidate)
                if is_sensitive_artifact_path(local_cand, session_dir):
                    return "[blocked-path]" + trailing_punct
                try:
                    if os.path.lexists(local_cand):
                        if not path_is_under(local_cand, session_dir):
                            return "[blocked-path]" + trailing_punct
                        st = os.lstat(local_cand)
                        if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
                            return "[blocked-path]" + trailing_punct
                except OSError:
                    return "[blocked-path]" + trailing_punct
            return m.group(0)

        p = candidate
        if p.startswith("file://"):
            p = p[len("file://"):]
        elif p.startswith("file:"):
            p = p[len("file:"):]
        elif "://" in p:
            return "[blocked-path]" + trailing_punct

        is_tilde = False
        if p == "~":
            p = session_dir
            is_tilde = True
        elif p.startswith("~/"):
            p = os.path.join(session_dir, p[2:])
            is_tilde = True

        if not os.path.isabs(p):
            target_path = os.path.normpath(os.path.join(session_dir, p))
        else:
            target_path = os.path.normpath(p)

        if any(path_is_under(target_path, root) for root in allowed_roots):
            if not is_tilde and p != session_dir and is_sensitive_artifact_path(target_path, session_dir):
                return "[blocked-path]" + trailing_punct
            if is_tilde and p != session_dir and is_sensitive_artifact_path(target_path, session_dir):
                return "[blocked-path]" + trailing_punct
            try:
                if os.path.lexists(target_path):
                    st = os.lstat(target_path)
                    if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
                        return "[blocked-path]" + trailing_punct
            except OSError:
                return "[blocked-path]" + trailing_punct
            if is_tilde:
                return "@" + target_path + trailing_punct
            return m.group(0)
        return "[blocked-path]" + trailing_punct

    return _AT_TOKEN_RE.sub(_replace, prompt)


def validate_add_dir(path: str) -> tuple[bool, str]:
    """Validate /add-dir path: must exist as dir and sit under allowed roots.

    Session dir is always allowed; extra roots from config.add_dir_roots.
    Returns (ok, message_or_resolved_path).
    """
    raw = (path or "").strip()
    if not raw:
        return False, "路径为空"
    sess_dir = get_session_dir()
    expanded = os.path.expanduser(raw)
    if not os.path.isabs(expanded):
        # Relative paths resolve against session dir
        expanded = os.path.join(sess_dir, expanded)
    try:
        resolved = os.path.realpath(expanded)
    except OSError as e:
        return False, f"无法解析路径: {e}"
    if not os.path.isdir(resolved):
        return False, "路径不存在或不是目录"

    allowed_roots = [sess_dir]
    for r in getattr(config, "add_dir_roots", []) or []:
        if r:
            allowed_roots.append(os.path.expanduser(r))

    if not any(path_is_under(resolved, root) for root in allowed_roots):
        return False, (
            "路径不在允许范围内。"
            "仅允许你的工作区"
            + (" 或管理员已开放的目录" if config.add_dir_roots else "")
            + "。"
        )
    return True, resolved


def is_first_message(session_dir: str, backend: str = "") -> bool:
    """Check if this user has no existing conversation for the given backend.

    Uses a per-backend flag file ``.initialized.<backend>`` so that agy and
    grok sessions are tracked independently.  When *backend* is empty the
    legacy shared ``.initialized`` file is checked (backward compatibility).
    """
    if backend:
        return not os.path.exists(
            os.path.join(session_dir, f".initialized.{backend}")
        )
    return not os.path.exists(os.path.join(session_dir, ".initialized"))


def mark_initialized(session_dir: str, backend: str = "") -> None:
    """Create .initialized flag file after first message.

    When *backend* is given, writes ``.initialized.<backend>`` instead of
    the legacy shared ``.initialized`` — this prevents cross-backend
    contamination (e.g. an agy success marking grok as "initialized").
    """
    flag_name = f".initialized.{backend}" if backend else ".initialized"
    try:
        os.makedirs(session_dir, exist_ok=True)
        try:
            os.chmod(session_dir, 0o700)
        except OSError:
            pass
        with open(os.path.join(session_dir, flag_name), "w") as f:
            f.write("1")
    except OSError as e:
        logger.error("Failed to mark session initialized: %s", e)


def clear_initialized(session_dir: str, backend: str = "") -> None:
    """Remove .initialized flag(s) to force a fresh session on next message.

    When *backend* is given, removes ``.initialized.<backend>`` and also the
    legacy shared ``.initialized`` (so old installs are cleaned up too).
    When *backend* is empty, removes the legacy shared flag only.
    """
    names = [f".initialized.{backend}", ".initialized"] if backend else [".initialized"]
    for name in names:
        flag = os.path.join(session_dir, name)
        try:
            if os.path.exists(flag):
                os.remove(flag)
        except OSError as e:
            logger.warning("Failed to clear %s: %s", flag, e)


def clean_output(text: str) -> str:
    """Remove ANSI escape codes and HTML tags from CLI output."""
    text = ANSI_RE.sub("", text)
    text = HTML_TAG_RE.sub("", text)
    text = _MULTI_NEWLINE_RE.sub("\n\n", text)
    return text.strip()


# ---------------------------------------------------------------------------
# WeChat error reply format (fixed header + body)
# ---------------------------------------------------------------------------

# Shown when backend returns successfully but with no display text.
# Empty output after a successful run is, in practice, an exhausted-quota
# signal (agy/grok/codex CLI stay exit-0 and just print nothing) — phrased
# objectively here (could be quota or a dropped connection) and rendered as a
# standard style-B card so it satisfies `is_bridge_formatted_reply`.
EMPTY_REPLY = (
    "🟡 **未收到助手回复**\n"
    "> 后端未返回内容，可能是额度耗尽或连接中断。\n"
    "> 请稍后重试，或发送 `/new` 开启新对话。"
)


# Titles used for upstream throttle / quota user replies (🟡 notice style).
# Keep in sync with format_cli_error branches and is_upstream_throttle_reply.
# Short-window throttle (retryable by default) vs account/daily quota (no spam retry).
RETRYABLE_THROTTLE_TITLES = (
    "助手通道繁忙",
    "请求较多",
)
QUOTA_TITLES = (
    "额度相关",
    "额度已用尽",
    "当前模型额度已用尽",
    "当前账号额度已用尽",
)
THROTTLE_TITLES = RETRYABLE_THROTTLE_TITLES + QUOTA_TITLES

# Header of style-B cards. Only the single leading colour dot is permitted
# (no double-wrapped emoji). The optional `· detail` inline tail is produced
# by format_ok(inline=True). Deliberately strict: a free-text model reply such
# as "❌ something looks off..." or "🔴 普通文字" must NOT match.
_BRIDGE_BUBBLE_HEADER_RE = re.compile(
    r"^(?P<mark>[🔴🟡])\s+\*\*(?P<title>[^*]+?)\*\*(?:\s+·\s+.*)?$"
)

# Known bridge-generated card titles (🔴 error / 🟡 warn-notice). A plain AI
# reply may legitimately start with e.g. `🔴 **重点**` — that must NOT be
# mistaken for a bridge bubble (which would skip mark_initialized and suppress
# re-formatting). The header alone is not sufficient: the captured title must
# also be a title the bridge actually emits.
# Keep in sync with format_cli_error / format_timeout_error /
# format_upstream_retry_notice / EMPTY_REPLY / format_* notices / main.py and
# the five backends' format_error/format_notice/format_warn call sites.
_KNOWN_BRIDGE_BUBBLE_TITLES: frozenset[str] = frozenset({
    # format_cli_error categories
    "未登录", "账号需要验证", "请求内容过大", "会话内容过长",
    "请求参数无效", "当前模型额度已用尽", "当前账号额度已用尽",
    "额度已用尽", "额度相关", "助手通道繁忙",
    "请求较多", "网络错误", "助手连接中断", "模型响应超时",
    "权限不足", "超时", "会话不存在", "模型无效", "助手不可用",
    "未找到", "执行失败", "模型不可用",
    # format_timeout_error / format_upstream_retry_notice
    "处理超时", "上游繁忙，正在重试",
    # EMPTY_REPLY
    "未收到助手回复",
    # format_oversized_artifact_notice / format_artifact_send_failure_notice
    "文件过大", "文件未能发送",
    # main.py / 5 backends: format_error / format_notice / format_warn titles
    "危险操作确认", "危险", "提醒", "上游冷却中",  # incl. test titles
    "缺少依赖", "缺少参数", "工作区异常", "消息处理失败",
    "未授权用户", "图片处理失败", "文件处理失败", "没听清语音",
    "暂不支持该消息类型", "上下文安全提示", "当前助手引擎",
    "当前状态", "当前模型", "当前工作目录", "目录不允许",
    "微信端不支持", "该功能已禁用", "该指令在微信端禁用",
    "该指令当前不支持 dsh 引擎", "查询超时",
    "工作目录数量已达上限 (16)", "附加目录数量已达上限 (16)",
    "写入人格文档失败", "读取人格文档失败", "清除人格文档失败",
    "重置人格文档失败", "人格已重置", "人格已重置为全局默认",
    "人格文档不存在", "人格文档已更新", "人格文档已清除",
    "全局默认人格文档不存在", "本就无人格文档",
    "无法获取模型列表", "模型不存在",
    "已停止当前任务", "已取消", "对话已重置",
    "失败", "面板",  # generic titles used in format_* smoke tests
    "会话初始化失败", "发现新版本", "执行出错", "文件太大了",
    "未知引擎", "消息过长", "空的消息",
    "已添加工作目录", "已记录工作目录", "已清空工作目录",
    "当前没有可清空的对话", "当前没有正在执行的任务",
    "助手说明", "扩展工具说明", "版本信息",
    "wechatbridge 支持指令 (agy)", "wechatbridge 支持指令 (codex)",
    "wechatbridge 支持指令 (dsh)", "wechatbridge 支持指令 (grok)",
    "wechatbridge 支持指令 (pig)",
    "codex 可用模型", "codex 可用模型（参考）", "codex 的 agents",
    "可用模型 (pig)", "/add-dir 用法", "/persona 用法",
})


def _quote_detail(detail: str) -> str:
    """Render *detail* as a Markdown quote block (one `> ` prefix per line).

    Blank lines become a bare `>` so quoting survives round-trips. Fence lines
    and their interior code are emitted verbatim (no `> ` prefix) so triple-
    backtick code blocks are not broken by quoting. Only the trailing newline
    is stripped; interior line structure is preserved.
    """
    lines = (detail or "").rstrip("\n").split("\n")
    out: list[str] = []
    in_fence = False
    for ln in lines:
        stripped = ln.lstrip()
        if stripped.startswith("```"):
            # Fence markers (open and close) and nothing else inside a quote.
            in_fence = not in_fence
            out.append(ln)
        elif in_fence:
            out.append(ln)
        else:
            out.append(("> " + ln) if ln else ">")
    return "\n".join(out)


def format_error(
    title: str,
    detail: str = "",
    *,
    emoji: str = "🔴",
    quote_detail: bool = True,
) -> str:
    """Style-B error card: `🔴 **title**` followed by a quoted detail block.

    No `#`/`##` headings and no double-wrapped emoji. ``quote_detail=False``
    keeps the detail as plain Markdown (used when it contains code fences).
    ``emoji`` is overridable for callers that need a different colour dot.
    """
    mark = (emoji or "🔴").strip() or "🔴"
    title = (title or "错误").strip().replace("\n", " ")
    detail = (detail or "").strip()
    if not detail:
        return f"{mark} **{title}**"
    body = _quote_detail(detail) if quote_detail else detail
    return f"{mark} **{title}**\n{body}"


def format_notice(title: str, detail: str = "", *, quote_detail: bool = True) -> str:
    """Style-B notice card with 🟡 (throttle / quota / retry / reminders)."""
    return format_error(title, detail, emoji="🟡", quote_detail=quote_detail)


def format_warn(title: str, detail: str = "", *, quote_detail: bool = True) -> str:
    """Style-B warning card with 🟡 (warning / oversized / failed / danger)."""
    return format_error(title, detail, emoji="🟡", quote_detail=quote_detail)


def format_ok(
    title: str,
    detail: str = "",
    *,
    inline: bool = False,
) -> str:
    """Style-B success card with 🟢.

    ``inline=True`` with a short single-line detail yields a compact one-line
    card (`🟢 **title** · detail`); otherwise a standard quoted card.
    """
    mark = "🟢"
    title = (title or "完成").strip().replace("\n", " ")
    detail = (detail or "").strip()
    if inline and detail and "\n" not in detail:
        return f"{mark} **{title}** · {detail}"
    return format_error(title, detail, emoji=mark)


def format_info(
    title: str,
    detail: str = "",
    *,
    quote_detail: bool = False,
) -> str:
    """Style-B info card with ⚪ (info panels: /help, /status, /version, …).

    Detail keeps its original Markdown (lists / code fences) by default.
    """
    return format_error(title, detail, emoji="⚪", quote_detail=quote_detail)


def format_switch_ok(title: str, backend: str, model: str) -> str:
    """Compact one-line success card for mode/model/backend switches.

    Carries the current engine and model label so the user can confirm the
    active context without a second ``/status`` call.
    """
    backend = (backend or "?").strip() or "?"
    model = (model or "默认").strip() or "默认"
    return format_ok(title, f"当前 `{backend}` / `{model}`", inline=True)


def is_bridge_formatted_reply(text: str) -> bool:
    """True if *text* is already a style-B formatted card.

    Used so backends never re-run format_cli_error on an already-formatted
    display (which would wash a 🟡 throttle copy into a generic 🔴 failure),
    and so zero-exit structured errors count as failed (no mark_initialized).
    """
    if not text or not isinstance(text, str):
        return False
    header = text.lstrip().split("\n", 1)[0].strip()
    match = _BRIDGE_BUBBLE_HEADER_RE.match(header)
    if not match:
        return False
    return match.group("title").strip() in _KNOWN_BRIDGE_BUBBLE_TITLES


def format_oversized_artifact_notice(art_name: str, size_mb: float) -> str:
    """User-facing text when an artifact is too large to send back to WeChat.

    Must never include server absolute paths — only the display name and size.
    """
    name = (art_name or "file").replace("`", "'").strip() or "file"
    return format_warn(
        "文件过大",
        f"`{name}` {float(size_mb):.1f} MB\n"
        "文件已生成，但太大无法发到微信。请到服务器目录获取，或让我改小后再试。",
    )


# Internal reason codes for format_artifact_send_failure_notice
_ARTIFACT_FAIL_REASONS = {
    "skipped": "不在允许回传的目录内，已跳过",
    "not_found": "文件不存在或不是普通文件",
    "send_failed": "发送失败，请稍后重试",
    "error": "发送出错，请稍后重试",
}


def format_artifact_send_failure_notice(art_name: str, reason: str) -> str:
    """User-facing text when an artifact cannot be sent back to WeChat.

    ``reason`` is an internal code: skipped / not_found / send_failed / error.
    Must never include server absolute paths — only the display name and
    reason. The display name is redacted through :func:`_redact_live_key`
    so a live key embedded in the artifact filename can never ride the
    notice back to the user.
    """
    name = _redact_live_key((art_name or "file").replace("`", "'").strip()) or "file"
    detail = _ARTIFACT_FAIL_REASONS.get(reason) or _ARTIFACT_FAIL_REASONS["error"]
    return format_warn("文件未能发送", f"`{name}`\n{detail}")


# Guard against Python's 4300-digit int() conversion limit on hostile input.
_RESET_PART_MAX_DIGITS = 6
_RESET_UNIT_SECONDS = {"d": 86400, "h": 3600, "m": 60, "s": 1}


def _extract_reset_seconds(raw: str) -> int:
    """Total seconds of the first ``Resets in ...`` hint in *raw*, or 0.

    Parses the matched duration case-insensitively. Each numeric segment is
    clamped to at most 6 significant digits so a pathological 4300-digit
    number cannot raise ``ValueError`` in ``int()``. Returns 0 when no hint
    is present or the computed total is non-positive.
    """
    match = _RESETS_IN_RE.search(raw or "")
    if not match:
        return 0
    total = 0
    for num, unit in _RESET_PART_RE.findall(match.group(1).lower()):
        digits = num.lstrip("0")[:_RESET_PART_MAX_DIGITS] or "0"
        total += int(digits) * _RESET_UNIT_SECONDS.get(unit, 0)
    return total if total > 0 else 0


def _extract_reset_hint_cn(raw: str) -> str:
    """Parse an upstream ``Resets in 142h4m22s`` hint into safe Chinese.

    Accepts ``d``/``h``/``m``/``s`` components in any order (e.g. ``2d3h``,
    ``45m10s``, ``30s``). Durations >= 24h are folded into days + hours;
    shorter ones into hours + minutes, or just minutes. Returns an empty
    string when no hint is present or its total is non-positive. The raw
    English is never echoed.
    """
    total_seconds = _extract_reset_seconds(raw)
    if total_seconds <= 0:
        return ""
    total_minutes = total_seconds // 60
    # Sub-minute durations still deserve an approximate lower bound.
    if total_minutes == 0:
        return "约 1 分钟后重置"
    days, rem = divmod(total_minutes, 24 * 60)
    hours, minutes = divmod(rem, 60)
    if days:
        return f"约 {days} 天 {hours} 小时后重置"
    if hours:
        return f"约 {hours} 小时 {minutes} 分钟后重置"
    return f"约 {minutes} 分钟后重置"


def _classify_cli_error(raw_message: str, *, backend: str = "") -> ErrorCategory:
    """Classify a backend error string into an :class:`ErrorCategory`.

    ``ErrorCategory`` inherits ``str``, so all historical callers comparing
    the result to a plain label (``== "auth"``) keep working unchanged.
    This is a pure function (no I/O, no logging).
    """
    raw = clean_output(raw_message or "") or ""
    lower = raw.lower()
    backend = (backend or "").strip().lower()

    # --- 1. Payload / request body too large (413) --------------------------------
    # Match explicit payload/body-size phrases first to avoid
    # catching a bare 413 that appears in dates or path segments.
    if _PAYLOAD_SIZE_RE.search(lower):
        return ErrorCategory.PAYLOAD_TOO_LARGE
    # HTTP 413 with surrounding context (status/code/http prefix or JSON \"code\":413)
    if _HTTP_413_RE.search(lower) or _JSON_413_RE.search(lower):
        return ErrorCategory.PAYLOAD_TOO_LARGE

    # --- 2. Context / token limit -------------------------------------------------
    if _CONTEXT_TOKEN_RE.search(lower):
        return ErrorCategory.CONTEXT_TOO_LARGE
    # INVALID_ARGUMENT or RESOURCE_EXHAUSTED combined with context/token max signals
    if _ISAE_RE.search(lower) and _CTX_KW_RE.search(lower):
        return ErrorCategory.CONTEXT_TOO_LARGE

    # --- 3. Generic INVALID_ARGUMENT (not payload/context) ------------------------
    if "invalid_argument" in lower:
        return ErrorCategory.INVALID_ARGUMENT

    # --- 4. Auth / login ----------------------------------------------------------
    if backend == "codex":
        if (
            "codex login" in lower
            or "codex_api_key" in lower
            or "codex api key" in lower
            or "codex api-key" in lower
            or "authentication required" in lower
            or "not authenticated" in lower
            or "not logged in" in lower
            or "logged out" in lower
            or "login required" in lower
            or "log in to continue" in lower
            or "login to continue" in lower
            or "must be logged in" in lower
            or "you must be logged in" in lower
            or "no valid credentials" in lower
            or "missing credentials" in lower
            or "invalid credentials" in lower
            or "credentials required" in lower
            or "please log in" in lower
            or "please login" in lower
            or "unauthorized" in lower
            or "401" in lower and ("auth" in lower or "token" in lower or "login" in lower)
        ):
            return ErrorCategory.AUTH

    if backend == "pig":
        if (
            "no api key found" in lower
            or "invalid api key" in lower
            or "incorrect api key" in lower
            or (
                "failed to resolve" in lower
                and ("api key" in lower or "api_key" in lower or "apikey" in lower)
            )
            or _WORD_401_RE.search(lower)
        ):
            return ErrorCategory.AUTH

    if (
        "not signed in" in lower
        or "authenticate" in lower
        or "login --device" in lower
        or "grok login" in lower
        or "please log in" in lower
        or "please login" in lower
        or "not authenticated" in lower
        or "unauthorized" in lower
        or "401" in lower and ("auth" in lower or "token" in lower or "login" in lower)
        or ("xai_api_key" in lower and ("sign" in lower or "login" in lower or "auth" in lower))
        or "api_key" in lower and ("missing" in lower or "invalid" in lower or "required" in lower)
    ):
        return ErrorCategory.AUTH

    # --- 4.5 Account verification / eligibility (non-retryable) ---------------
    # Must come strictly BEFORE resource_exhausted so "Eligibility check
    # failed: RESOURCE_EXHAUSTED" lands here instead of triggering throttle retry.
    if (
        "eligibility check failed" in lower
        or "not eligible" in lower
        or "verify your account" in lower
    ):
        return ErrorCategory.ACCOUNT_VERIFY

    # --- 5. Third-party / account quota FIRST -------------------------------------
    # dmit's real stderr is "Third-party quota reached … Resets in 142h4m22s.
    # AGY_ERROR: RESOURCE_EXHAUSTED (code 429) …" — it must classify as a
    # long-term quota (zero retry), NOT as retryable resource_exhausted /
    # bare_429. Hence quota checks strictly precede all three of those.
    # Must still come AFTER context_too_large and account_verify.
    if _THIRD_PARTY_QUOTA_RE.search(lower):
        return ErrorCategory.THIRD_PARTY_QUOTA

    # A bare `Resets in Xs` hint is NOT by itself a long-term quota: short
    # windows (e.g. `Resets in 3s`, `Resets in 30s`) are retryable rate limits.
    # Only treat it as quota when the window is long (>= 600s / 10 minutes)
    # or an explicit `quota` keyword is also present. Never classify a plain
    # `rate limit` / `too many requests` message as quota via this hint.
    reset_seconds = _extract_reset_seconds(raw)
    has_rate_limit_feature = (
        "rate limit" in lower
        or "rate_limit" in lower
        or "too many requests" in lower
    )
    bare_reset_is_quota = (
        bool(_RESETS_IN_RE.search(lower))
        and (reset_seconds >= 600 or "quota" in lower)
        and not has_rate_limit_feature
    )

    if (
        "quota exceeded" in lower
        or "quota_exceeded" in lower
        or "exceeded your quota" in lower
        or "daily quota" in lower
        or "usage limit" in lower
        or "quota reached" in lower
        or bare_reset_is_quota
        or (
            "quota" in lower
            and (
                "exceed" in lower
                or "exhaust" in lower
                or "limit" in lower
                or "daily" in lower
                or "insufficient" in lower
            )
        )
    ):
        return ErrorCategory.QUOTA

    if (
        "resource_exhausted" in lower
        or "resource exhausted" in lower
    ):
        return ErrorCategory.RESOURCE_EXHAUSTED

    if (
        "rate limit" in lower
        or "rate_limit" in lower
        or "too many requests" in lower
    ):
        return ErrorCategory.RATE_LIMIT

    # Bare 429 fallback — word-boundary so "1429" / "x4290" do not match.
    if _WORD_429_RE.search(lower) or _HTTP_429_RE.search(lower):
        return ErrorCategory.BARE_429

    # --- 6. Agent stream interrupted ----------------------------------------------
    if (
        "subscriber fell behind updates" in lower
        or "connection to the agent was interrupted" in lower
        or "conversation update stream failed" in lower
        or bool(_STALLED_RE.search(lower))
    ):
        return ErrorCategory.AGENT_STREAM_INTERRUPTED

    # --- 7. Network ---------------------------------------------------------------
    if (
        "connection refused" in lower
        or "connection reset" in lower
        or "network is unreachable" in lower
        or "name or service not known" in lower
        or "temporary failure in name resolution" in lower
        or "ssl" in lower and ("error" in lower or "certificate" in lower)
        or "econnreset" in lower
        or "econnrefused" in lower
        or "fetch failed" in lower
        or "socket hang up" in lower
    ):
        return ErrorCategory.NETWORK

    # Cloudflare / reverse-proxy gateway blips (pig → Magpie over CF tunnel).
    if (
        _HTTP_5XX_NET_RE.search(lower)
        or "bad gateway" in lower
        or "service unavailable" in lower
    ):
        return ErrorCategory.NETWORK

    # --- 8. Timeout / cascade -----------------------------------------------------
    if "timeout waiting for cascade" in lower or "timeout waiting for response" in lower:
        return ErrorCategory.CASCADE_TIMEOUT

    # Magpie upstream stream idle timeout: "The backend sent nothing for
    # 570000 ms" (HTTP 504 surfaced by magpie-gemini-web waitTimer).
    if "sent nothing for" in lower:
        return ErrorCategory.CASCADE_TIMEOUT

    # Gateway timeouts (504 upstream, 524 Cloudflare origin timeout).
    if (
        _HTTP_5XX_TIMEOUT_RE.search(lower)
        or "gateway time-out" in lower
        or "gateway timeout" in lower
    ):
        return ErrorCategory.TIMEOUT

    if "timeout" in lower or "timed out" in lower or "deadline exceeded" in lower:
        return ErrorCategory.TIMEOUT

    # --- 9. Permission / misc specific --------------------------------------------
    if "permission" in lower and ("denied" in lower or "refuse" in lower or "rejected" in lower):
        return ErrorCategory.PERMISSION

    if (
        "no session found" in lower
        or "session not found" in lower
        or "failed to load session" in lower
        or "corrupt session" in lower
        or "not a valid pi session" in lower
        or "session: empty file" in lower
        or "session file" in lower
    ):
        return ErrorCategory.SESSION_NOT_FOUND

    if "model" in lower and (
        "not found" in lower
        or "unknown" in lower
        or "invalid" in lower
        or "does not exist" in lower
        or "unsupported" in lower
        or "not supported" in lower
        or "no such" in lower
    ):
        return ErrorCategory.MODEL_INVALID

    if "command not found" in lower or "not a command" in lower:
        return ErrorCategory.COMMAND_NOT_FOUND

    if "not found" in lower or "no such file" in lower or "enoent" in lower:
        return ErrorCategory.NOT_FOUND

    return ErrorCategory.UNKNOWN


def _render_cli_error(
    category: ErrorCategory,
    raw: str,
    *,
    backend: str = "",
    model: str = "",
) -> str:
    """Render the user-facing Chinese card for an already-classified error.

    Pure rendering: no I/O, no classification, no structured state.  Kept
    separate so ``build_cli_error_result`` can classify once and reuse both
    the card and the category without a second classification pass.
    ``raw`` is expected pre-cleaned and non-empty (defaults to ``未知错误``).
    """
    # --- category → user-facing copy -----------------------------------------------
    if category == "auth":
        cmd = (backend or "agy").strip() or "agy"
        return format_error(
            "未登录",
            f"当前 `{cmd}` 账号尚未登录或凭证失效，请到服务器运行 `{cmd}` 重新登录后再试。",
        )

    if category == "account_verify":
        cmd = (backend or "agy").strip() or "agy"
        return format_error(
            "账号需要验证",
            f"当前 `{cmd}` 账号未通过资格检查，请在服务器运行 `{cmd}` 按提示完成验证后重试。",
        )

    if category == "payload_too_large":
        return format_error(
            "请求内容过大",
            (
                "本次发送的内容超出服务端限制。\n"
                "如果已续聊很久，请发 `/new` 开始新会话；\n"
                "若新会话仍失败，请减少本次文字、图片或文件。"
            ),
        )

    if category == "context_too_large":
        return format_error(
            "会话内容过长",
            (
                "会话累积内容超出模型上下文限制。\n"
                "请发 `/new` 开始新会话后重试。"
            ),
        )

    if category == "invalid_argument":
        return format_error(
            "请求参数无效",
            "本次输入参数有误，请检查内容后重试。",
        )

    # --- third-party / account quota: long-term, zero retry -----------------------
    # Generic across all backends: the title names the exhausted scope (model
    # vs account) and the body names the exact backend/model plus the action
    # that backend actually supports (dsh has no /models).
    if category in ("third_party_quota", "quota"):
        reset_hint = _extract_reset_hint_cn(raw)
        reset_part = f"（{reset_hint}）" if reset_hint else ""
        backend_name = (backend or "").strip()
        model_name = (model or "").strip()
        if model_name:
            title = "当前模型额度已用尽"
        elif not backend_name and not reset_hint:
            title = "额度已用尽"
        else:
            title = "当前账号额度已用尽"
        if backend_name and model_name:
            exhausted = f"当前 `{backend_name}` 模型 `{model_name}` 配额已达上限"
        elif model_name:
            exhausted = f"当前模型 `{model_name}` 配额已达上限"
        elif backend_name:
            exhausted = f"当前 `{backend_name}` 账号配额已达上限"
        else:
            exhausted = "当前账号或模型配额已达上限"
        if category == "third_party_quota":
            action = "发送 `/models` 切换至 Gemini 或其他模型，或发送 `/backend` 切换引擎。"
        elif backend_name.lower() == "dsh":
            action = "请稍后再试，或发送 `/backend` 切换其他引擎。"
        else:
            action = "发送 `/models` 切换其他模型，或发送 `/backend` 切换引擎。"
        return format_notice(
            title,
            f"{exhausted}{reset_part}。\n{action}",
        )

    # --- throttle / quota (🟡 notice style) ----------------------------------------
    if category == "resource_exhausted":
        return format_notice(
            "助手通道繁忙",
            "上游助手通道暂时限流或繁忙，请稍等片刻再试。",
        )

    if category == "rate_limit":
        return format_notice(
            "请求较多",
            "当前请求较多，请稍后再试。",
        )

    if category == "bare_429":
        return format_notice(
            "助手通道繁忙",
            "上游暂时限流或繁忙，请稍等片刻再试。",
        )

    if category == "network":
        return format_error("网络错误", "连不上服务，请检查网络后重试。")

    if category == "agent_stream_interrupted":
        return format_error(
            "助手连接中断",
            (
                "助手响应流意外中断。\n"
                "请发 `/new` 开始新会话或稍后再试。"
            ),
        )

    if category == "cascade_timeout":
        return format_error(
            "模型响应超时",
            "模型响应超时，请稍后重试或简化指令。",
        )

    if category == "permission":
        return format_error("权限不足", "没有执行该操作的权限。")

    if category == "timeout":
        return format_error("超时", "等待响应超时，请稍后重试。")

    if category == "session_not_found":
        return format_error(
            "会话不存在",
            "上一轮对话记录已过期，请重新发一次消息即可。",
        )

    if category == "model_invalid":
        return format_error("模型无效", "指定的模型不可用，请用 `/models` 查看后重选。")

    if category == "command_not_found":
        return format_error(
            "助手不可用",
            "助手程序未正确安装或配置，请检查服务器配置或发送 `/backend` 切换其它助手引擎。",
        )

    if category == "not_found":
        return format_error("未找到", "请求的资源或文件不存在。")

    # Unknown: fixed Chinese only — never echo English raw to WeChat users.
    # Log the cleaned detail server-side for diagnosis (already ANSI/HTML-stripped).
    if raw != "未知错误":
        logger.warning(
            "format_cli_error unknown detail backend=%s: %s",
            backend or "?",
            raw[:300],
        )
    return format_error(
        "执行失败",
        "这次没处理好，请稍后再试。若连续失败，可发送 `/new` 开启新对话或 `/backend` 切换引擎。",
    )




def format_cli_error(raw_message: str, *, backend: str = "", model: str = "") -> str:
    """Map backend stderr/JSON error text into a short Chinese user reply.

    Never put English raw blobs or internal path/env names into user text.
    Details stay in the server log only.  Preserved public signature for the
    many display-only call sites and card-format tests.
    """
    raw = clean_output(raw_message or "") or "未知错误"
    category = _classify_cli_error(raw, backend=backend)
    logger.info(
        "format_cli_error backend=%s category=%s",
        backend or "?",
        category,
    )
    return _render_cli_error(category, raw, backend=backend, model=model)


def build_cli_error_result(
    raw_message: str,
    *,
    backend: str = "",
    model: str = "",
    artifacts: list | None = None,
) -> RunResult:
    """Classify once and build a structured error ``RunResult``.

    Users get the same card as ``format_cli_error``; production control flow
    gets a reliable ``status`` / ``error_category`` to branch on.
    """
    raw = clean_output(raw_message or "") or "未知错误"
    category = _classify_cli_error(raw, backend=backend)
    logger.info(
        "format_cli_error backend=%s category=%s",
        backend or "?",
        category,
    )
    return RunResult(
        text=_render_cli_error(category, raw, backend=backend, model=model),
        artifacts=list(artifacts or []),
        status=status_for_category(category),
        error_category=category,
        backend=backend,
        raw_error=raw_message or "",
        model=model,
    )

def format_timeout_error(timeout: int, backend: str = "") -> str:
    """User-facing timeout bubble for run_* TimeoutError branches."""
    detail = (
        f"超过 {timeout} 秒未完成，已终止本次任务。"
        "建议将问题拆小后重试，或发送 `/new` 开启新对话。"
    )
    return format_error("处理超时", detail)


def build_timeout_result(timeout: int, backend: str = "") -> RunResult:
    """Structured ``RunResult`` for ``run_*`` TimeoutError branches."""
    return RunResult(
        text=format_timeout_error(timeout, backend),
        artifacts=[],
        status=RunStatus.TIMEOUT,
        error_category=ErrorCategory.TIMEOUT,
        backend=backend,
    )


def is_upstream_throttle_reply(text: str) -> bool:
    """True if *text* is a bridge-formatted 🟡 throttle/quota user reply.

    Requires a real style-B notice card (🟡 + **title**) so free-form model
    replies that merely mention e.g. ``**请求较多**`` do not trigger retry.
    Covers both short-window throttle and quota titles (caller decides policy).
    """
    if not is_bridge_formatted_reply(text):
        return False
    body = text.lstrip()
    if not body.startswith("🟡"):
        return False
    for title in THROTTLE_TITLES:
        if f"**{title}**" in body:
            return True
    return False


def is_upstream_quota_reply(text: str) -> bool:
    """True if *text* is a bridge-formatted 🟡 quota notice (not short-window)."""
    if not is_upstream_throttle_reply(text):
        return False
    return any(f"**{title}**" in text.lstrip() for title in QUOTA_TITLES)


def classify_upstream_failure(text: str) -> str | None:
    """Return ``\"throttle\"``, ``\"quota\"``, or None for non-upstream failures."""
    if not is_upstream_throttle_reply(text):
        return None
    if is_upstream_quota_reply(text):
        return "quota"
    return "throttle"


def format_upstream_retry_notice(retry_n: int, retry_max: int) -> str:
    """A: mid-flight retry notice (sent before backoff sleep)."""
    return format_notice(
        "上游繁忙，正在重试",
        f"第 {retry_n}/{retry_max} 次重试，请稍候…",
    )


# ---------------------------------------------------------------------------
# Per-user preference persistence (per-backend model/effort/mode memory)
# ---------------------------------------------------------------------------

KNOWN_BACKENDS = ("agy", "grok", "codex", "dsh", "pig")
BACKEND_SCOPED_KEYS = ("model", "effort", "mode")


def _default_backend() -> str:
    b = getattr(config, "backend", "agy") or "agy"
    return b if b in KNOWN_BACKENDS else "agy"


def _empty_backend_slot() -> dict:
    return {"model": "", "effort": "", "mode": ""}


def _slot_from(data) -> dict:
    """Normalize a by_backend slot to model/effort/mode strings."""
    if not isinstance(data, dict):
        return _empty_backend_slot()
    return {
        "model": data.get("model") or "",
        "effort": data.get("effort") or "",
        "mode": data.get("mode") or "",
    }


def default_prefs() -> dict:
    """Fresh prefs: empty model/effort/mode means CLI built-in default."""
    backend = _default_backend()
    return {
        "model": "",
        "effort": "",
        "mode": "",
        "add_dirs": [],
        "backend": backend,
        "by_backend": {b: _empty_backend_slot() for b in KNOWN_BACKENDS},
    }


def normalize_prefs(data: dict | None) -> dict:
    """Fill defaults, migrate flat prefs → by_backend, ensure structure.

    Migration (no by_backend yet): copy top-level model/effort/mode into the
    *current* backend slot only; other backends stay empty (project default).
    """
    base = default_prefs()
    if not isinstance(data, dict):
        return base

    backend = data.get("backend") or base["backend"]
    if backend not in KNOWN_BACKENDS:
        backend = base["backend"]

    model = data.get("model") if data.get("model") is not None else ""
    effort = data.get("effort") if data.get("effort") is not None else ""
    mode = data.get("mode") if data.get("mode") is not None else ""
    if not isinstance(model, str):
        model = str(model) if model else ""
    if not isinstance(effort, str):
        effort = str(effort) if effort else ""
    if not isinstance(mode, str):
        mode = str(mode) if mode else ""

    add_dirs = data.get("add_dirs", [])
    if not isinstance(add_dirs, list):
        add_dirs = []

    raw_by = data.get("by_backend")
    if isinstance(raw_by, dict):
        by_backend = {b: _slot_from(raw_by.get(b)) for b in KNOWN_BACKENDS}
        # Keep any extra backend keys only if well-formed (forward-compatible)
        for k, v in raw_by.items():
            if k not in by_backend and isinstance(v, dict):
                by_backend[k] = _slot_from(v)
    else:
        # Legacy flat file: attribute current active fields to current backend only
        by_backend = {b: _empty_backend_slot() for b in KNOWN_BACKENDS}
        by_backend[backend] = {
            "model": model or "",
            "effort": effort or "",
            "mode": mode or "",
        }

    return {
        "model": model or "",
        "effort": effort or "",
        "mode": mode or "",
        "add_dirs": add_dirs,
        "backend": backend,
        "by_backend": by_backend,
    }


def sync_active_to_memory(prefs: dict) -> None:
    """Write top-level model/effort/mode into by_backend[current backend]."""
    backend = prefs.get("backend") or _default_backend()
    if backend not in KNOWN_BACKENDS:
        backend = _default_backend()
        prefs["backend"] = backend
    by = prefs.setdefault("by_backend", {})
    if not isinstance(by, dict):
        by = {}
        prefs["by_backend"] = by
    slot = _empty_backend_slot()
    for k in BACKEND_SCOPED_KEYS:
        slot[k] = prefs.get(k) or ""
    by[backend] = slot
    # Ensure sibling backends exist
    for b in KNOWN_BACKENDS:
        if b not in by or not isinstance(by.get(b), dict):
            by[b] = _empty_backend_slot()


def apply_memory_to_active(prefs: dict, backend: str) -> None:
    """Load by_backend[backend] into top-level model/effort/mode.

    Empty slot → empty active fields (CLI default / project default).
    """
    if backend not in KNOWN_BACKENDS:
        backend = _default_backend()
    by = prefs.get("by_backend") if isinstance(prefs.get("by_backend"), dict) else {}
    slot = _slot_from(by.get(backend))
    for k in BACKEND_SCOPED_KEYS:
        prefs[k] = slot.get(k) or ""


def switch_backend_prefs(prefs: dict, new_backend: str) -> tuple[str, str]:
    """Snapshot current backend memory, switch, restore target memory.

    Returns (old_backend, new_backend). Mutates prefs in place.
    First visit to a backend leaves model/effort/mode empty (CLI default).
    """
    if new_backend not in KNOWN_BACKENDS:
        raise ValueError(f"unknown backend: {new_backend}")
    old = prefs.get("backend") or _default_backend()
    if old not in KNOWN_BACKENDS:
        old = _default_backend()
    # Persist whatever is active under the backend we are leaving
    prefs["backend"] = old
    sync_active_to_memory(prefs)
    prefs["backend"] = new_backend
    apply_memory_to_active(prefs, new_backend)
    # Keep target slot materialised even if empty
    sync_active_to_memory(prefs)
    return old, new_backend


def update_active_prefs(**fields) -> dict:
    """Load prefs, update top-level fields, mirror into current backend memory, save.

    Use for /model, /planning and any backend-scoped preference change.
    Unknown keys are still written to the top level (e.g. add_dirs) but only
    model/effort/mode are mirrored into by_backend.
    """
    prefs = load_prefs()
    for k, v in fields.items():
        if v is None:
            prefs[k] = "" if k in BACKEND_SCOPED_KEYS else v
        else:
            prefs[k] = v
    if any(k in BACKEND_SCOPED_KEYS for k in fields):
        sync_active_to_memory(prefs)
    save_prefs(prefs)
    return prefs


def format_model_label(model: str) -> str:
    """Human-readable model for switch replies."""
    model = (model or "").strip()
    if not model:
        return "默认（未指定）"
    return model


def load_prefs() -> dict:
    """Load the single-workspace preferences (normalized + migrated).

    After normalize, active model/effort/mode are re-aligned from
    by_backend[current] so a stale top-level field cannot outlive memory.
    """
    session_dir = get_session_dir()
    prefs_path = os.path.join(session_dir, "prefs.json")
    try:
        if os.path.exists(prefs_path):
            with open(prefs_path, "r") as f:
                data = json.load(f)
            prefs = normalize_prefs(data)
            apply_memory_to_active(prefs, prefs.get("backend") or _default_backend())
            return prefs
    except (OSError, json.JSONDecodeError) as e:
        logger.warning("Failed to load prefs: %s", e)
    return default_prefs()


def save_prefs(prefs: dict) -> None:
    """Save the single-workspace preferences to prefs.json."""
    session_dir = get_session_dir()
    os.makedirs(session_dir, exist_ok=True)
    prefs_path = os.path.join(session_dir, "prefs.json")
    try:
        payload = normalize_prefs(prefs)
        # Prefer caller's active fields / backend / add_dirs / by_backend
        for k in BACKEND_SCOPED_KEYS:
            if k in prefs:
                payload[k] = prefs.get(k) or ""
        if prefs.get("backend") in KNOWN_BACKENDS:
            payload["backend"] = prefs["backend"]
        if isinstance(prefs.get("add_dirs"), list):
            payload["add_dirs"] = prefs["add_dirs"]
        if isinstance(prefs.get("by_backend"), dict):
            for b, slot in prefs["by_backend"].items():
                payload["by_backend"][b] = _slot_from(slot)
            for b in KNOWN_BACKENDS:
                payload["by_backend"].setdefault(b, _empty_backend_slot())
        # Current backend slot always mirrors active model/effort/mode
        sync_active_to_memory(payload)
        # tmp + os.replace 原子写，避免崩溃留下半截 prefs.json
        tmp_path = prefs_path + ".tmp"
        with open(tmp_path, "w") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, prefs_path)
        # Keep caller's dict in sync with what was written
        prefs.update(payload)
    except OSError as e:
        logger.error("Failed to save prefs: %s", e)


# ---------------------------------------------------------------------------
# Dangerous prompt detection
# ---------------------------------------------------------------------------

# Confirm gate: hardcoded dangerous keyword fallbacks (used when config.confirm_keywords is empty)
# Prefer concrete shell/destructive patterns; avoid bare Chinese words like「删除」that false-positive daily chat.
_DANGEROUS_KEYWORDS = [
    "rm -rf /", "rm -rf/*", "rm -rf ~", "rm -rf~",
    "curl |sh", "curl|sh", "curl | bash", "curl|bash",
    "wget -o- | sh", "wget|sh", "wget|bash",
    "mkfs.", "mkfs ", "dd if=", ":(){", "fork bomb",
    "chmod -r 777 /", "chmod -r 777/",
    "drop table", "drop database",
    "format c:", "del /f /s",
    "格式化磁盘", "格式化硬盘", "清空系统", "删掉所有", "删除全部",
    "卸载系统",
]


def is_dangerous(prompt: str) -> bool:
    """Check if a prompt contains dangerous keywords.

    Uses config.confirm_keywords if non-empty, otherwise falls back to
    the hardcoded _DANGEROUS_KEYWORDS list.
    """
    keywords = config.confirm_keywords if config.confirm_keywords else _DANGEROUS_KEYWORDS
    lower = prompt.lower()
    for kw in keywords:
        if kw.lower() in lower:
            return True
    return False


# ---------------------------------------------------------------------------
# Model/effort parsing
# ---------------------------------------------------------------------------

def parse_model_effort(model: str) -> tuple[str, str | None]:
    """Split 'gemini-3.6-flash-high' -> ('gemini-3.6-flash', 'high').

    Returns (base_model, embedded_effort) where embedded_effort is None if
    the model name does not end with -high, -medium, or -low.
    """
    for suffix in ("-high", "-medium", "-low"):
        if model.endswith(suffix):
            base = model[: -len(suffix)]
            effort = suffix[1:]  # strip leading dash
            return base, effort
    return model, None


# ---------------------------------------------------------------------------
# agy model canonicalization
# ---------------------------------------------------------------------------

# agy CLI ground truth (2026-12-03, `agy models` output + live resolver logs):
#   - Model ids carry effort as a suffix: <family>-<low|medium|high|xhigh>.
#   - Families with suffixed ids: gemini-4-neon (low/medium/high/xhigh),
#     gemini-4-carbon, gemini-4-hydrogen (low/medium/high/xhigh),
#     claude-opus-5-5, claude-sonnet-5-5. No -max ids exist.
#   - `--model <family>-<eff>` + `--effort` is a hard error
#     ("conflicts with --effort"); `--effort` alone is accepted and applied
#     to the current/default model.
#   - Bare family names are aliases agy resolves itself
#     (e.g. claude-sonnet-5-5 -> claude-sonnet-5-5-high), so passing a bare
#     known-family name never fabricates an id.
# Invariant: NEVER emit a model id agy does not know — only fold effort into
# a suffix for families that actually ship suffixed ids.
_AGY_SUFFIX_FAMILIES = frozenset({
    "gemini-4-neon",
    "gemini-4-carbon",
    "gemini-4-hydrogen",
    "claude-opus-5-5",
    "claude-sonnet-5-5",
})
_AGY_DEFAULT_SUFFIXES = frozenset({"low", "medium", "high"})
_AGY_XHIGH_SUFFIXES = frozenset({"low", "medium", "high", "xhigh"})
# Suffix levels `agy models` actually lists.
_AGY_FAMILY_SUFFIXES: dict[str, frozenset] = {
    "gemini-4-neon": _AGY_XHIGH_SUFFIXES,
    "gemini-4-hydrogen": _AGY_XHIGH_SUFFIXES,
}
_AGY_LEVEL_ORDER = ("low", "medium", "high", "xhigh", "max")
_AGY_SUFFIXES = ("-low", "-medium", "-high", "-xhigh", "-max")


def canonical_agy_model(model: str, effort: str | None) -> str:
    """Return an agy model id guaranteed to exist in `agy models` (or a bare
    alias agy can resolve); never fabricate an id.

    Rules:
      - model carries a recognized level suffix (`-low`/`-medium`/`-high`/
        `-xhigh`/`-max`):
          * known family + level it ships -> keep the id verbatim (model
            wins over any separate effort value); warns when a stored
            effort disagrees with the suffix.
          * known family + level it does not ship -> clamp to the family's
            highest shipped level with a warning.
          * unknown family -> strip the suffix with a warning and treat
            the base as an unknown model (never forward a suffixed id we
            cannot verify).
      - known family + any other trailing word (e.g. a typo'd level like
        `-ultra`) -> warn and fall back to the bare family alias.
      - known suffix family + valid effort -> append '-' + effort; levels
        not shipped for that family clamp to the family's highest shipped
        level (default: ``high``) with a warning.
      - known suffix family + no effort -> pass the bare family alias
        through; agy resolves its own default level.
      - unknown model -> pass through verbatim; if effort is set, warn that
        it is dropped (we never suffix unknown names).
      - empty model -> return ''.
    """
    m = (model or "").strip()
    if not m:
        return ""
    e = (effort or "").strip().lower()
    # Strip/resolve trailing level-looking suffixes first. Loop so chained
    # suffixes (e.g. "foo-xhigh-xhigh") fully unwind.
    while True:
        stripped = False
        for s in _AGY_SUFFIXES:
            if m.endswith(s) and len(m) > len(s):
                base, level = m[: -len(s)], s[1:]
                if base in _AGY_SUFFIX_FAMILIES:
                    allowed = _AGY_FAMILY_SUFFIXES.get(base, _AGY_DEFAULT_SUFFIXES)
                    if level in allowed:
                        # Real shipped id; the model's own suffix wins over
                        # any separately stored effort (model wins).
                        if e and e != level:
                            logger.warning(
                                "stored effort %r is not applied: model id %r "
                                "already carries suffix %r and the model name "
                                "takes precedence",
                                e, m, level,
                            )
                        return m
                    ceiling = max(
                        allowed, key=_AGY_LEVEL_ORDER.index
                    )
                    logger.warning(
                        "agy model id %r carries level %r that family %s does "
                        "not ship; clamping to %r (highest available: %s)",
                        m, level, base, f"{base}-{ceiling}",
                        ", ".join(sorted(allowed)),
                    )
                    return f"{base}-{ceiling}"
                logger.warning(
                    "agy model %r carries level suffix %r but %r is not a "
                    "verified suffix family; stripping the suffix instead of "
                    "forwarding an unverifiable id",
                    m, level, base,
                )
                m = base
                stripped = True
                break
        if not stripped:
            break
    # No recognized level suffix: a known family followed by any other
    # trailing word (typo'd level, e.g. "gemini-4-argon-ultra") still must
    # not go out verbatim — fall back to the bare family alias.
    for fam in _AGY_SUFFIX_FAMILIES:
        if m.startswith(fam + "-"):
            logger.warning(
                "agy model %r looks like family %s plus unrecognized level "
                "%r; falling back to bare family alias %r",
                m, fam, m[len(fam) + 1 :], fam,
            )
            m = fam
            break
    if m in _AGY_SUFFIX_FAMILIES:
        if e in ("low", "medium", "high", "xhigh", "max"):
            allowed = _AGY_FAMILY_SUFFIXES.get(m, _AGY_DEFAULT_SUFFIXES)
            if e not in allowed:
                ceiling = max(allowed, key=_AGY_LEVEL_ORDER.index)
                logger.warning(
                    "agy model %s does not ship effort %r; clamping to %r "
                    "(highest available: %s)",
                    m, e, ceiling, ", ".join(sorted(allowed)),
                )
                e = ceiling
            return f"{m}-{e}"
        # No effort (or unrecognized value): bare alias is valid; agy
        # resolves its default level server-side.
        return m
    if e in ("low", "medium", "high", "xhigh", "max"):
        logger.warning(
            "effort %r ignored for unknown agy model %r: suffix folding only "
            "applies to known families %s; passing the model name verbatim",
            e, m, sorted(_AGY_SUFFIX_FAMILIES),
        )
    return m


# ---------------------------------------------------------------------------
# Subprocess environment and process management
# ---------------------------------------------------------------------------

def _is_sensitive_env_name(name: str) -> bool:
    """True if env var name looks like a secret (prefix, segment, or suffix)."""
    u = (name or "").upper()
    if not u:
        return False
    if u.startswith(_SENSITIVE_PREFIXES):
        return True
    if u.endswith(_SENSITIVE_SUFFIXES):
        return True
    if "API_KEY" in u or "ACCESS_KEY" in u or "SECRET_KEY" in u or "AUTH_TOKEN" in u:
        return True
    for part in _ENV_NAME_SPLIT_RE.split(u):
        if part in _SENSITIVE_SEGMENTS:
            return True
    return False


def sanitize_env(session_dir: str) -> dict:
    """Build a clean environment dict for CLI subprocesses.

    Strips sensitive vars (including XAI_API_KEY / OPENAI_API_KEY style names),
    sets HOME (and USERPROFILE on Windows) to session_dir for per-user isolation.
    """
    env = {
        k: v for k, v in os.environ.items()
        if not _is_sensitive_env_name(k)
    }
    env["HOME"] = session_dir
    if sys.platform == "win32":
        env["USERPROFILE"] = session_dir
    return env


# Temporary / cache roots under each user session (safe to expire file-by-file).
_SESSION_TEMP_REL_DIRS = (
    "images",
    "files",
    ".cache",
    os.path.join(".gemini", "antigravity-cli", "scratch"),
    os.path.join(".gemini", "antigravity-cli", "crashes"),
    os.path.join(".gemini", "antigravity-cli", "log"),
    os.path.join(".gemini", "antigravity-cli", "cache"),
    os.path.join(".grok", "logs"),
    os.path.join(".codex", "logs"),
    os.path.join(".dsh", "logs"),
    os.path.join(".dsh", "cache"),
    os.path.join(".pig", "agent", "logs"),
    os.path.join(".pig", "logs"),
    os.path.join(".pig", "cache"),
)

# pig 7d temp roots — a pig turn (bash tool) can replace any ancestor
# (.pig, .pig/agent) or the leaf itself with a symlink onto a foreign tree;
# the periodic cleaner then walks/removes the target's files. These get an
# lstat-level ancestor+leaf check before _remove_old_files_under. Legacy
# backends are untouched (existing behaviour, out of this branch's scope).
_SESSION_TEMP_PIG_REL_DIRS = frozenset({
    os.path.join(".pig", "agent", "logs"),
    os.path.join(".pig", "logs"),
    os.path.join(".pig", "cache"),
})

# Dialogue history — cleaned as *units* (never split SQLite sidecars / session trees).
_HISTORY_CONVERSATIONS_REL = os.path.join(
    ".gemini", "antigravity-cli", "conversations"
)
_HISTORY_BRAIN_REL = os.path.join(".gemini", "antigravity-cli", "brain")
_HISTORY_KNOWLEDGE_REL = os.path.join(".gemini", "antigravity-cli", "knowledge")
_HISTORY_GROK_SESSIONS_REL = os.path.join(".grok", "sessions")
_HISTORY_CODEX_SESSIONS_REL = os.path.join(".codex", "sessions")
_HISTORY_PIG_SESSIONS_REL = os.path.join(".pig", "agent", "sessions")

# SQLite sidecar suffixes that must share fate with the main ``*.db`` file.
_SQLITE_SIDECAR_TAILS = ("-wal", "-shm", "-journal")


def _is_dangling_symlink(path: str) -> bool:
    """True if path is a symlink whose target does not resolve.

    Uses ``lstat`` first so we never mistake a plain missing path for a link.
    ``os.path.exists`` follows the final hop — False means dangling. Unlink
    still tolerates races (ENOENT) in the caller.
    """
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISLNK(st.st_mode):
        return False
    try:
        return not os.path.exists(path)
    except OSError:
        return True


def _unlink_quiet(path: str) -> bool:
    """Unlink path; True if removed. ENOENT (race) counts as already gone."""
    try:
        os.unlink(path)
        return True
    except FileNotFoundError:
        return True
    except OSError as e:
        logger.warning("Session cleanup failed %s: %s", path, e)
        return False


def _remove_old_files_under(root: str, cutoff: float) -> int:
    """Delete files under root older than cutoff; prune empty subdirs.

    For independent temp files only (images/cache/scratch). Does not remove
    ``root`` itself. Returns number of files removed.

    Dangling symlinks (file or dir links, e.g. stale venv ``bin/python`` /
    ``lib64``) are removed immediately — they are never useful and previously
    caused getmtime noise. Intact files/links still age out by ``lstat`` mtime.
    """
    if not os.path.isdir(root):
        return 0
    removed = 0
    try:
        # followlinks=False: never walk through session symlinks into host trees
        for dirpath, dirnames, filenames in os.walk(
            root, topdown=False, followlinks=False
        ):
            # Dir symlinks (and some platforms' file links) may appear in dirnames
            for dn in list(dirnames):
                dpath = os.path.join(dirpath, dn)
                if _is_dangling_symlink(dpath):
                    if _unlink_quiet(dpath):
                        removed += 1
                        logger.info(
                            "Session cleanup: removed dangling dir link %s", dpath
                        )
            for fn in filenames:
                path = os.path.join(dirpath, fn)
                try:
                    if os.path.islink(path):
                        # 悬空链接立刻删；完好链接仍按自身 mtime 过期
                        if _is_dangling_symlink(path) or os.lstat(path).st_mtime < cutoff:
                            if _unlink_quiet(path):
                                removed += 1
                                logger.info("Session cleanup: removed %s", path)
                        continue
                    if not os.path.isfile(path):
                        continue
                    if os.lstat(path).st_mtime < cutoff:
                        os.remove(path)
                        removed += 1
                        logger.info("Session cleanup: removed %s", path)
                except FileNotFoundError:
                    # raced with another cleaner / process
                    continue
                except OSError as e:
                    logger.warning("Session cleanup failed %s: %s", path, e)
            if dirpath == root:
                continue
            try:
                # With followlinks=False, dirpath is a real dir we entered — only
                # prune when empty (never follow/remove host trees via symlinks).
                if not os.path.islink(dirpath) and not os.listdir(dirpath):
                    os.rmdir(dirpath)
            except OSError:
                pass
    except OSError as e:
        logger.warning("Session cleanup walk failed %s: %s", root, e)
    return removed


def _pig_temp_root_untrusted(user_dir: str, rel: str) -> bool:
    """True when the ``user_dir/rel`` chain contains a symlink component or
    the cleaning root's realpath escapes ``user_dir``.

    ``os.walk(..., followlinks=False)`` only stops descent into symlinked
    *sub*directories — a symlinked ``.pig`` / ``.pig/agent`` ancestor (or
    the leaf root itself, which ``isdir`` happily follows) still retargets
    the delete pass onto a foreign tree. Every existing component between
    ``user_dir`` (exclusive) and the root (inclusive) is lstat'd; a missing
    component just stops the walk (nothing to traverse). Components above
    ``user_dir`` stay trusted — ``session_base_dir``/<name> is
    bridge-owned. Mirrors the symlink part of
    This IS the shared implementation: :func:`_pig_sessions_tree_untrusted`
    delegates here with the ``.pig/agent/sessions`` relative chain.
    """
    base = os.path.abspath(user_dir)
    root = os.path.join(base, rel)
    cur = base
    for comp in [c for c in rel.split(os.sep) if c and c != os.curdir]:
        cur = os.path.join(cur, comp)
        try:
            st = os.lstat(cur)
        except OSError:
            break  # component missing — nothing to traverse or delete
        if stat.S_ISLNK(st.st_mode):
            return True
    try:
        real_root = os.path.realpath(root)
        real_base = os.path.realpath(base)
    except OSError:
        return True
    if real_root != real_base and not real_root.startswith(real_base + os.sep):
        return True
    return False


def _file_mtime(path: str) -> float | None:
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


def _tree_newest_mtime(root: str, *, stop_at: float | None = None) -> float | None:
    """Newest *file* mtime under root (directory mtimes are ignored).

    Parent dirs get a fresh mtime on mkdir/unlink of children; using them would
    keep idle trees forever or falsely mark them active. Empty trees fall back
    to the directory mtime so empty shells can still be pruned.

    ``stop_at``: once any file's mtime >= stop_at is seen, return it immediately
    (unit is still active — no need to walk the remaining history files).
    """
    if os.path.isfile(root) or os.path.islink(root):
        return _file_mtime(root)
    if not os.path.isdir(root):
        return _file_mtime(root)
    newest: float | None = None
    try:
        for dirpath, _, filenames in os.walk(root):
            for fn in filenames:
                m = _file_mtime(os.path.join(dirpath, fn))
                if m is not None and (newest is None or m > newest):
                    newest = m
                if stop_at is not None and m is not None and m >= stop_at:
                    return m
    except OSError as e:
        logger.warning("Session cleanup mtime walk failed %s: %s", root, e)
    if newest is None:
        return _file_mtime(root)
    return newest


def _paths_newest_mtime(paths: list[str], *, stop_at: float | None = None) -> float | None:
    newest: float | None = None
    for path in paths:
        if os.path.isdir(path) and not os.path.islink(path):
            m = _tree_newest_mtime(path, stop_at=stop_at)
        else:
            m = _file_mtime(path)
        if m is not None and (newest is None or m > newest):
            newest = m
        if stop_at is not None and m is not None and m >= stop_at:
            return m
    return newest


def _delete_path_unit(path: str) -> int:
    """Remove a file or directory tree. Returns number of *files* removed (est.)."""
    removed = 0
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            for dirpath, _, filenames in os.walk(path):
                removed += len(filenames)
            shutil.rmtree(path)
            logger.info("Session cleanup: removed tree %s", path)
        elif os.path.lexists(path):
            os.remove(path)
            removed = 1
            logger.info("Session cleanup: removed %s", path)
    except OSError as e:
        logger.warning("Session cleanup failed %s: %s", path, e)
    return removed


def _remove_idle_unit(paths: list[str], cutoff: float) -> int:
    """If the unit's newest mtime is older than cutoff, delete every path in it.

    Re-checks mtime immediately before delete (narrows TOCTOU). Keeps the whole
    unit if *any* member is still fresh — never splits SQLite sidecars.
    """
    paths = [p for p in paths if os.path.lexists(p)]
    if not paths:
        return 0
    newest = _paths_newest_mtime(paths, stop_at=cutoff)
    if newest is None or newest >= cutoff:
        return 0
    # Re-check right before mutating
    newest2 = _paths_newest_mtime(paths, stop_at=cutoff)
    if newest2 is None or newest2 >= cutoff:
        return 0
    removed = 0
    for path in paths:
        removed += _delete_path_unit(path)
    return removed


def _sqlite_unit_key(filename: str) -> str | None:
    """Map ``id.db`` / ``id.db-wal`` / ``id.db-shm`` / ``id.db-journal`` → ``id.db``.

    Returns None if the name is not a SQLite main DB or known sidecar.
    """
    if filename.endswith(".db"):
        return filename
    for tail in _SQLITE_SIDECAR_TAILS:
        # e.g. foo.db-wal → foo.db
        suf = ".db" + tail
        if filename.endswith(suf):
            return filename[: -len(tail)]
    return None


def _clean_conversation_dbs(conv_dir: str, cutoff: float) -> int:
    """Expire idle agy conversation SQLite DBs as whole units (db+wal+shm)."""
    if not os.path.isdir(conv_dir):
        return 0
    groups: dict[str, list[str]] = {}
    loose: list[str] = []
    try:
        names = os.listdir(conv_dir)
    except OSError as e:
        logger.warning("Session cleanup list failed %s: %s", conv_dir, e)
        return 0
    for name in names:
        path = os.path.join(conv_dir, name)
        if os.path.isdir(path) and not os.path.islink(path):
            # Unexpected subdir: treat as tree unit
            loose.append(path)
            continue
        key = _sqlite_unit_key(name)
        if key is not None:
            groups.setdefault(key, []).append(path)
        else:
            loose.append(path)
    removed = 0
    for key, members in groups.items():
        removed += _remove_idle_unit(members, cutoff)
    for path in loose:
        removed += _remove_idle_unit([path], cutoff)
    return removed


def _clean_child_units(parent: str, cutoff: float) -> int:
    """Expire each direct child (file or directory tree) by its newest mtime."""
    if not os.path.isdir(parent):
        return 0
    removed = 0
    try:
        names = os.listdir(parent)
    except OSError as e:
        logger.warning("Session cleanup list failed %s: %s", parent, e)
        return 0
    for name in names:
        path = os.path.join(parent, name)
        removed += _remove_idle_unit([path], cutoff)
    return removed


def _clean_grok_sessions(sessions_root: str, cutoff: float) -> int:
    """Expire idle grok session trees: sessions/<cwd-key>/<session-id>/ as units.

    Top-level index files (e.g. session_search.sqlite) are their own units.
    Empty cwd-key dirs are pruned afterward.
    """
    if not os.path.isdir(sessions_root):
        return 0
    removed = 0
    try:
        names = os.listdir(sessions_root)
    except OSError as e:
        logger.warning("Session cleanup list failed %s: %s", sessions_root, e)
        return 0
    for name in names:
        path = os.path.join(sessions_root, name)
        if os.path.isfile(path) or os.path.islink(path):
            removed += _remove_idle_unit([path], cutoff)
            continue
        if not os.path.isdir(path):
            continue
        # cwd-key bucket: expire each session-id child as a full tree
        try:
            children = os.listdir(path)
        except OSError as e:
            logger.warning("Session cleanup list failed %s: %s", path, e)
            continue
        for child in children:
            child_path = os.path.join(path, child)
            removed += _remove_idle_unit([child_path], cutoff)
        try:
            if not os.listdir(path):
                os.rmdir(path)
                logger.info("Session cleanup: removed empty dir %s", path)
        except OSError:
            pass
    return removed


def _clean_codex_sessions(sessions_root: str, cutoff: float) -> int:
    """Expire idle codex rollout files: sessions/YYYY/MM/DD/rollout-*.jsonl(.zst).

    Unlike grok (which buckets by cwd-key), codex stores per-session rollouts
    under date buckets. We expire individual rollout files by mtime (each file
    is one session) and prune now-empty day/month/year directories.

    Compressed rollouts (``rollout-*.jsonl.zst`` — feature off by default but
    forward-compatible with /tmp/codex-src) are treated exactly like ``.jsonl``.
    Only files whose name is ``rollout-*.jsonl`` or ``rollout-*.jsonl.zst`` are
    ever touched here; auth.json / config / AGENTS.md / other session files are
    never deleted by this function.
    """
    if not os.path.isdir(sessions_root):
        return 0
    removed = 0
    try:
        years = os.listdir(sessions_root)
    except OSError as e:
        logger.warning("Session cleanup list failed %s: %s", sessions_root, e)
        return 0
    for year in years:
        yp = os.path.join(sessions_root, year)
        if not os.path.isdir(yp):
            continue
        try:
            months = os.listdir(yp)
        except OSError as e:
            logger.warning("Session cleanup list failed %s: %s", yp, e)
            continue
        for month in months:
            mp = os.path.join(yp, month)
            if not os.path.isdir(mp):
                continue
            try:
                days = os.listdir(mp)
            except OSError as e:
                logger.warning("Session cleanup list failed %s: %s", mp, e)
                continue
            for day in days:
                dp = os.path.join(mp, day)
                if not os.path.isdir(dp):
                    continue
                try:
                    files = os.listdir(dp)
                except OSError as e:
                    logger.warning("Session cleanup list failed %s: %s", dp, e)
                    continue
                for fn in files:
                    if not (
                        fn.startswith("rollout-")
                        and (fn.endswith(".jsonl") or fn.endswith(".jsonl.zst"))
                    ):
                        continue
                    fp = os.path.join(dp, fn)
                    try:
                        if os.path.isfile(fp) and os.lstat(fp).st_mtime < cutoff:
                            os.remove(fp)
                            removed += 1
                            logger.info("Session cleanup: removed codex rollout %s", fp)
                    except OSError as e:
                        logger.warning("Session cleanup failed %s: %s", fp, e)
                _try_rmdir_empty(dp)
            _try_rmdir_empty(mp)
        _try_rmdir_empty(yp)
    return removed


# ---------------------------------------------------------------------------
# Active pig session registry (TTL cleaner vs. running subprocess coordination)
#
# The periodic history cleaner runs on a worker thread while run_pig holds the
# per-user session on the event loop. A .jsonl older than the TTL could be
# lstat'ed as "expired", then pig re-opens it for --continue, then the stale
# unlink lands anyway — losing the just-resumed conversation. Registration
# makes the cleaner skip any session tree that is actively in use.
# ---------------------------------------------------------------------------

_ACTIVE_PIG_LOCK = threading.Lock()
# {sessions_stable_key: refcount} — see _pig_session_stable_key.
_ACTIVE_PIG_SESSIONS: dict = {}

# Serializes a run_pig registration against the TTL cleaner's check→delete
# window for ONE sessions tree. A ``threading.Lock`` is created lazily per
# stable key — and only once the sessions tree is known to exist (or a run
# is about to create it), so the dict does not accumulate entries for users
# that never ran pig. It is held only for the registration on the runner
# side and for the per-root check+delete on the cleaner side — never for
# disk traversal of the whole user tree, never for the subprocess run.
_PIG_SESSION_CLEAN_LOCKS: dict = {}


def _pig_session_stable_key(user_dir: str) -> str:
    """Stable identity for a user's ``.pig/agent/sessions`` tree.

    Anchored ONLY on the bridge-owned ``user_dir``: the realpath walk
    stops there, then the fixed ``.pig/agent/sessions`` suffix is
    appended WITHOUT resolving. A pig turn (bash tool) may retarget any
    component below ``user_dir`` — e.g. swap ``sessions`` for a symlink
    onto a decoy — but realpath'ing the attacker-controlled chain would
    derive a DIFFERENT key mid-run: the cleaner would compute K2 while
    run_pig registered K1, blinding ``_pig_session_root_active`` (active
    skip lost → 7d roots cleaned during a live turn) and forking the
    clean lock (check→walk no longer mutual-excluded → the old
    validate→``os.walk`` TOCTOU reopens). Resolving only up to
    ``user_dir`` keeps registration key == lookup key for the whole
    turn; the lstat chain checks in ``_pig_temp_root_untrusted`` /
    ``_pig_sessions_tree_untrusted`` still refuse a swapped chain before
    any delete.
    """
    try:
        real_user = os.path.realpath(user_dir)
    except OSError:
        real_user = os.path.abspath(user_dir)
    return os.path.join(real_user, _HISTORY_PIG_SESSIONS_REL)


def _pig_session_clean_lock(sessions_root: str) -> threading.Lock:
    """Return the per-sessions-tree cleaner/runner coordination lock."""
    key = _pig_session_stable_key(_pig_sessions_user_dir(sessions_root))
    with _ACTIVE_PIG_LOCK:
        lock = _PIG_SESSION_CLEAN_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PIG_SESSION_CLEAN_LOCKS[key] = lock
        return lock


def _register_active_pig_session(sessions_root: str) -> str:
    """Register a pig sessions tree as in-use; returns its stable key.

    The registration runs under the per-session clean lock, so a TTL
    cleaner can never complete its delete pass between "no active
    sessions" and this registration taking effect: the cleaner either
    sees the active entry (and skips) or finishes its pass first. No
    mtime is touched — the 30d TTL keeps expiring strictly by real file
    mtime; idle history is not renewed by merely starting a run.

    Callers must run this off the event loop (``asyncio.to_thread``): it
    may wait on the cleaner's lock and must never stall the loop.
    """
    with _pig_session_clean_lock(sessions_root):
        key = _pig_session_stable_key(_pig_sessions_user_dir(sessions_root))
        with _ACTIVE_PIG_LOCK:
            _ACTIVE_PIG_SESSIONS[key] = _ACTIVE_PIG_SESSIONS.get(key, 0) + 1
    return key


def _unregister_active_pig_session(key: str) -> None:
    if not key:
        return
    with _ACTIVE_PIG_LOCK:
        n = _ACTIVE_PIG_SESSIONS.get(key, 0)
        if n <= 1:
            _ACTIVE_PIG_SESSIONS.pop(key, None)
        else:
            _ACTIVE_PIG_SESSIONS[key] = n - 1


def _pig_session_root_active(sessions_root: str) -> bool:
    """True if the sessions_root (or an ancestor of it) is currently active."""
    key = _pig_session_stable_key(_pig_sessions_user_dir(sessions_root))
    with _ACTIVE_PIG_LOCK:
        return any(key == k or key.startswith(k + os.sep) for k in _ACTIVE_PIG_SESSIONS)


def _pig_sessions_tree_untrusted(
    sessions_root: str, user_dir: str | None = None
) -> bool:
    """True when the ``user_dir`` → ``sessions_root`` chain contains a
    symlink component or the sessions realpath escapes ``user_dir``.

    Same trust boundary as :func:`_pig_temp_root_untrusted` (which is the
    shared implementation this delegates to): components at or above
    ``user_dir`` — ``session_base_dir``/<name> and the configured base
    itself — are bridge-owned and NOT re-validated. Walking lstat from
    ``/`` would permanently refuse every pig cleanup on hosts whose
    session store sits behind a symlinked path (e.g. ``/data`` →
    ``/mnt/vol1/data``): the attacker-writable surface is only the
    ``.pig`` / ``.pig/agent`` / ``sessions`` chain *below* user_dir.

    ``user_dir`` defaults to sessions_root's third ancestor
    (``.pig/agent/sessions`` → user_dir); callers pass it explicitly
    when known.
    """
    root = os.path.abspath(sessions_root)
    if user_dir is None:
        user_dir = os.path.dirname(
            os.path.dirname(os.path.dirname(root))
        )
    rel = os.path.relpath(root, os.path.abspath(user_dir))
    return _pig_temp_root_untrusted(user_dir, rel)


def _pig_sessions_user_dir(sessions_root: str) -> str:
    """Derive the owning user_dir from a ``.pig/agent/sessions`` root."""
    return os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(sessions_root)))
    )


def _clean_pig_temp_root_7d(user_dir: str, rel: str, cutoff: float) -> int:
    """7d TTL for a pig temp root (``.pig/agent/logs``/``.pig/logs``/
    ``.pig/cache``), mutual-excluded with in-flight pig runs.

    Holds the SAME ``_pig_session_clean_lock`` that run_pig's
    registration uses (keyed on this user_dir's stable
    ``realpath(user_dir)`` + ``.pig/agent/sessions`` suffix — never the
    attacker-swappable chain's realpath): a turn in flight makes
    ``_pig_session_root_active`` true → skip; otherwise the untrusted
    check and the delete pass run inside the lock, so a run can never
    register (or a bash turn retarget an ancestor) between validate and
    delete — the check→``os.walk`` TOCTOU is closed.
    """
    target = os.path.join(user_dir, rel)
    if not os.path.lexists(target):
        # Nothing to clean this round: skip BEFORE taking/creating the
        # per-sessions lock so users that never ran pig leave no entry
        # behind in _PIG_SESSION_CLEAN_LOCKS. No TOCTOU — a tree planted
        # later is picked up by the next pass.
        return 0
    sessions_root = os.path.join(
        user_dir, _HISTORY_PIG_SESSIONS_REL
    )
    lock = _pig_session_clean_lock(sessions_root)
    with lock:
        if _pig_session_root_active(sessions_root):
            return 0
        if _pig_temp_root_untrusted(user_dir, rel):
            logger.warning(
                "Session cleanup: refusing pig temp root with "
                "symlink/escape chain: %s", os.path.join(user_dir, rel),
            )
            return 0
        return _remove_old_files_under(
            os.path.join(user_dir, rel), cutoff
        )


def _clean_pig_sessions(sessions_root: str, cutoff: float) -> int:
    """Expire idle pig sessions: .pig/agent/sessions/<cwd-bucket>/*.jsonl.

    Only ``*.jsonl`` files older than *cutoff* are deleted (empty bucket
    dirs pruned afterwards); models.json/settings.json one level up are
    never touched. A symlinked sessions_root — or ANY symlinked ancestor
    component (.pig, .pig/agent, or the tree resolving outside its
    expected parent) — is never followed: it would retarget delete onto a
    foreign tree. A sessions_root currently registered as active (a
    run_pig in flight) is skipped entirely so a stale-mtime .jsonl that
    was just resumed is not unlinked.

    The whole check+delete runs under the per-session clean lock
    (keyed on the ``realpath(user_dir)`` + fixed-suffix stable key, so
    a mid-clean swap of the ``sessions`` chain can never fork the lock
    or blind the active check); a run_pig that registers under the same
    lock can therefore never interleave between this check and the
    delete — it either ran first (registration visible → skip) or waits
    until the cleaner is done (then registers on an already-pruned,
    empty tree). The lock is only created once the
    ``.pig/agent/sessions`` tree is known to exist, so users that never
    ran pig leave no entry behind.
    """
    if not os.path.isdir(sessions_root) or os.path.islink(sessions_root):
        return 0
    lock = _pig_session_clean_lock(sessions_root)
    with lock:
        # Re-check inside the lock: registration (or another cleaner)
        # may have landed between the isdir gate and lock acquisition.
        if not os.path.isdir(sessions_root):
            return 0
        if _pig_session_root_active(sessions_root):
            return 0
        if _pig_sessions_tree_untrusted(
            sessions_root, user_dir=_pig_sessions_user_dir(sessions_root)
        ):
            logger.warning(
                "Session cleanup: refusing pig sessions tree with "
                "symlink/escape ancestor: %s", sessions_root,
            )
            return 0
        return _clean_pig_sessions_locked(sessions_root, cutoff)


def _clean_pig_sessions_locked(sessions_root: str, cutoff: float) -> int:
    """Inner delete pass for :func:`_clean_pig_sessions` (clean lock held)."""
    removed = 0
    try:
        names = os.listdir(sessions_root)
    except OSError as e:
        logger.warning("Session cleanup list failed %s: %s", sessions_root, e)
        return 0
    for name in names:
        path = os.path.join(sessions_root, name)
        if os.path.islink(path):
            continue
        if os.path.isfile(path):
            if name.endswith(".jsonl"):
                try:
                    if os.lstat(path).st_mtime < cutoff:
                        os.remove(path)
                        removed += 1
                        logger.info("Session cleanup: removed pig session %s", path)
                except OSError as e:
                    logger.warning("Session cleanup failed %s: %s", path, e)
            continue
        if not os.path.isdir(path):
            continue
        try:
            children = os.listdir(path)
        except OSError as e:
            logger.warning("Session cleanup list failed %s: %s", path, e)
            continue
        for fn in children:
            fp = os.path.join(path, fn)
            if not fn.endswith(".jsonl"):
                continue
            try:
                if os.path.isfile(fp) and not os.path.islink(fp) and os.lstat(fp).st_mtime < cutoff:
                    os.remove(fp)
                    removed += 1
                    logger.info("Session cleanup: removed pig session %s", fp)
            except OSError as e:
                logger.warning("Session cleanup failed %s: %s", fp, e)
        _try_rmdir_empty(path)
    return removed


def _try_rmdir_empty(path: str) -> None:
    """Remove dir if it is now empty (used by codex date-bucket pruning)."""
    try:
        if not os.listdir(path):
            os.rmdir(path)
            logger.info("Session cleanup: removed empty dir %s", path)
    except OSError:
        pass


def _clean_user_history(user_dir: str, cutoff: float) -> int:
    """Unit-based dialogue history cleanup for one user session directory."""
    removed = 0
    removed += _clean_conversation_dbs(
        os.path.join(user_dir, _HISTORY_CONVERSATIONS_REL), cutoff
    )
    removed += _clean_child_units(
        os.path.join(user_dir, _HISTORY_BRAIN_REL), cutoff
    )
    removed += _clean_child_units(
        os.path.join(user_dir, _HISTORY_KNOWLEDGE_REL), cutoff
    )
    removed += _clean_grok_sessions(
        os.path.join(user_dir, _HISTORY_GROK_SESSIONS_REL), cutoff
    )
    removed += _clean_codex_sessions(
        os.path.join(user_dir, _HISTORY_CODEX_SESSIONS_REL), cutoff
    )
    removed += _clean_pig_sessions(
        os.path.join(user_dir, _HISTORY_PIG_SESSIONS_REL), cutoff
    )
    # Legacy dsh files directly under user_dir (migrated/obsolete)
    for fn in ("dsh_session_id", "dsh_memory.jsonl"):
        fp = os.path.join(user_dir, fn)
        try:
            if os.path.isfile(fp) and os.lstat(fp).st_mtime < cutoff:
                os.remove(fp)
                removed += 1
                logger.info("Session cleanup: removed legacy dsh file %s", fp)
        except OSError as e:
            logger.warning("Session cleanup failed for %s: %s", fp, e)
    return removed


def _dir_has_any_file(root: str) -> bool:
    if not os.path.isdir(root):
        return False
    # Iterative scandir stack: stop at the first regular file/link, closing
    # every scandir iterator (no full-tree os.walk when the first file exists).
    try:
        stack = [root]
        while stack:
            d = stack.pop()
            with os.scandir(d) as it:
                for entry in it:
                    if not entry.is_dir(follow_symlinks=False):
                        return True
                    stack.append(entry.path)
    except OSError:
        return False
    return False


def _clear_initialized_if_no_history(user_dir: str) -> dict:
    """Clear per-backend .initialized flags when that backend's history is gone.

    Returns a dict mapping cleared backend names to True.
    """
    cleared: dict[str, bool] = {}

    # grok: check only grok session dirs
    grok_has = _dir_has_any_file(os.path.join(user_dir, _HISTORY_GROK_SESSIONS_REL))
    if not grok_has:
        flag = os.path.join(user_dir, ".initialized.grok")
        if os.path.exists(flag):
            try:
                os.remove(flag)
                cleared["grok"] = True
                logger.info(
                    "Session cleanup: cleared .initialized.grok for %s (no grok history left)",
                    user_dir,
                )
            except OSError as e:
                logger.warning("Session cleanup: failed to clear %s: %s", flag, e)

    # codex: check only codex session dirs
    codex_has = _dir_has_any_file(os.path.join(user_dir, _HISTORY_CODEX_SESSIONS_REL))
    if not codex_has:
        flag = os.path.join(user_dir, ".initialized.codex")
        if os.path.exists(flag):
            try:
                os.remove(flag)
                cleared["codex"] = True
                logger.info(
                    "Session cleanup: cleared .initialized.codex for %s (no codex history left)",
                    user_dir,
                )
            except OSError as e:
                logger.warning("Session cleanup: failed to clear %s: %s", flag, e)
        # 会话历史已空，残留的 thread_id 指向已删除的 rollout，一并清掉
        tid = os.path.join(user_dir, ".codex_thread_id")
        if os.path.exists(tid):
            try:
                os.remove(tid)
            except OSError as e:
                logger.warning("Session cleanup: failed to clear %s: %s", tid, e)

    # agy: check only agy conversation/brain/knowledge dirs
    agy_has = any(
        _dir_has_any_file(os.path.join(user_dir, rel))
        for rel in (_HISTORY_CONVERSATIONS_REL, _HISTORY_BRAIN_REL, _HISTORY_KNOWLEDGE_REL)
    )
    if not agy_has:
        flag = os.path.join(user_dir, ".initialized.agy")
        if os.path.exists(flag):
            try:
                os.remove(flag)
                cleared["agy"] = True
                logger.info(
                    "Session cleanup: cleared .initialized.agy for %s (no agy history left)",
                    user_dir,
                )
            except OSError as e:
                logger.warning("Session cleanup: failed to clear %s: %s", flag, e)

    # pig: check only pig session dirs
    pig_has = _dir_has_any_file(os.path.join(user_dir, _HISTORY_PIG_SESSIONS_REL))
    if not pig_has:
        flag = os.path.join(user_dir, ".initialized.pig")
        if os.path.exists(flag):
            try:
                os.remove(flag)
                cleared["pig"] = True
                logger.info(
                    "Session cleanup: cleared .initialized.pig for %s (no pig history left)",
                    user_dir,
                )
            except OSError as e:
                logger.warning("Session cleanup: failed to clear %s: %s", flag, e)

    # dsh: transcripts live in host DSH_HOME/sessions or the bridge-private
    # state dir; clear .initialized.dsh only when no memory/session remains.
    # The bridge-private dir is resolved independently of session_dir, so the
    # active workspace maps to get_dsh_private_dir(); leftover historical
    # per-user dirs keep the legacy <dsh_state>/<name> lookup.
    user_name = os.path.basename(user_dir)
    try:
        active_ws = get_session_dir()
    except (OSError, ValueError):
        active_ws = ""
    try:
        if active_ws and os.path.realpath(user_dir) == os.path.realpath(active_ws):
            dsh_priv = get_dsh_private_dir()
        else:
            dsh_priv = os.path.join(get_dsh_state_dir(), user_name)
    except (OSError, ValueError):
        dsh_priv = os.path.join(get_dsh_state_dir(), user_name)
    dsh_has = (
        _dir_has_any_file(dsh_priv)
        or os.path.exists(os.path.join(user_dir, "dsh_memory.jsonl"))
        or os.path.exists(os.path.join(user_dir, "dsh_session_id"))
    )
    if not dsh_has:
        flag = os.path.join(user_dir, ".initialized.dsh")
        if os.path.exists(flag):
            try:
                os.remove(flag)
                cleared["dsh"] = True
                logger.info(
                    "Session cleanup: cleared .initialized.dsh for %s (no dsh history left)",
                    user_dir,
                )
            except OSError as e:
                logger.warning("Session cleanup: failed to clear %s: %s", flag, e)

    # Legacy: clean shared .initialized if no history at all
    if not grok_has and not agy_has and not codex_has and not dsh_has and not pig_has:
        flag = os.path.join(user_dir, ".initialized")
        if os.path.exists(flag):
            try:
                os.remove(flag)
                logger.info(
                    "Session cleanup: cleared legacy .initialized for %s (no history left)",
                    user_dir,
                )
            except OSError as e:
                logger.warning("Session cleanup: failed to clear %s: %s", flag, e)

    return cleared


def clean_session_data(
    retention_days: int | None = None,
    history_retention_days: int | None = None,
) -> int:
    """Remove old session artifacts under each user directory and host DSH_HOME.

    Two TTLs:
      - Temps (default ``session_retention_days``, often 7d): file-level mtime
        under images/files/.cache/scratch/logs/...
      - Dialogue history (default ``history_retention_days``, 30d): **unit** idle
        time = newest mtime in the unit. Units are:
          * agy ``conversations``: each ``*.db`` + ``*.db-wal/shm/journal`` together
          * agy ``brain`` / ``knowledge``: each top-level child tree/file
          * grok ``sessions``: each ``<cwd>/<session-id>/`` tree; top-level indexes alone
          * codex ``sessions``: date-bucketed ``rollout-*.jsonl`` files
          * dsh ``sessions`` (machine-wide $DSH_HOME/sessions): each ``<cwd>/<id>/`` tree

    Never splits a unit (prevents half-deleted SQLite DBs). Does **not** touch
    prefs, auth links, or CLI install trees.

    If a user's history dirs are fully empty after cleanup, removes
    ``.initialized`` so the next message starts a new conversation.

    Returns number of removed files (trees count as their file totals).
    """
    if retention_days is None:
        retention_days = config.session_retention_days
    if history_retention_days is None:
        history_retention_days = config.history_retention_days
    base = config.session_base_dir
    now = time.time()
    temp_cutoff = now - max(int(retention_days), 0) * 86400
    hist_cutoff = now - max(int(history_retention_days), 0) * 86400
    removed = 0
    if os.path.isdir(base):
        try:
            for name in os.listdir(base):
                if name.startswith("."):
                    continue
                user_dir = os.path.join(base, name)
                if not os.path.isdir(user_dir):
                    continue
                for rel in _SESSION_TEMP_REL_DIRS:
                    if rel in _SESSION_TEMP_PIG_REL_DIRS:
                        # pig roots: validate+delete under the run_pig
                        # clean lock — an in-flight turn (its bash tool
                        # may retarget .pig ancestors) always wins.
                        removed += _clean_pig_temp_root_7d(
                            user_dir, rel, temp_cutoff
                        )
                        continue
                    removed += _remove_old_files_under(
                        os.path.join(user_dir, rel), temp_cutoff
                    )
                removed += _clean_user_history(user_dir, hist_cutoff)
                _clear_initialized_if_no_history(user_dir)
        except OSError as e:
            logger.error("Session data cleanup error: %s", e)

    # Clean private dsh bridge state (single bridge-private workspace plus
    # any leftover historical per-user directories; nothing is moved).
    dsh_state_base = get_dsh_state_dir()
    if os.path.isdir(dsh_state_base):
        try:
            selected = get_dsh_private_dir()
        except (OSError, ValueError) as e:
            logger.warning("DSH private dir unresolvable, skipping: %s", e)
            selected = ""
        try:
            for uname in _workspace_child_names(dsh_state_base):
                upath = os.path.join(dsh_state_base, uname)
                if not os.path.isdir(upath):
                    continue
                removed += _remove_old_files_under(upath, hist_cutoff)
                if selected and os.path.realpath(upath) == os.path.realpath(selected):
                    # Active bridge-private workspace: keep the directory itself.
                    continue
                _try_rmdir_empty(upath)
        except OSError as e:
            logger.error("DSH bridge state data cleanup error: %s", e)

    # Clean legacy private dsh bridge data if present under session_base_dir (.dsh_bridge/<user_id>/...)
    legacy_dsh_bridge = os.path.join(base, ".dsh_bridge")
    if os.path.isdir(legacy_dsh_bridge):
        try:
            for uname in os.listdir(legacy_dsh_bridge):
                upath = os.path.join(legacy_dsh_bridge, uname)
                if os.path.isdir(upath):
                    removed += _remove_old_files_under(upath, hist_cutoff)
                    _try_rmdir_empty(upath)
            _try_rmdir_empty(legacy_dsh_bridge)
        except OSError as e:
            logger.error("Legacy DSH bridge data cleanup error: %s", e)

    # Machine-wide dsh session history cleanup (DSH_HOME/sessions/<cwd-key>/<id>/)
    # Only runs when WECHATBRIDGE_DSH_HOME was explicitly configured to prevent
    # wiping operator interactive sessions under default ~/.dsh
    if is_dsh_home_explicit():
        try:
            dsh_sessions = os.path.join(host_dsh_home(), "sessions")
            if os.path.isdir(dsh_sessions):
                removed += _clean_grok_sessions(dsh_sessions, hist_cutoff)
        except Exception as e:
            logger.error("DSH session cleanup error: %s", e)


    return removed


def clean_session_media(retention_days: int | None = None) -> int:
    """Backward-compatible alias for :func:`clean_session_data` (temps + history)."""
    return clean_session_data(retention_days=retention_days)


_FENCE_LINE_RE = re.compile(r"^\s*(`{3,})([^`]*)$")
_FENCE_MAX_TAG = 48


def _fence_line_info(line: str) -> tuple[int, str] | None:
    """Return ``(n_ticks, lang)`` for a fence delimiter line, else ``None``.

    ``n_ticks`` is the opener's exact backtick count (>=3); the language tag is
    everything after it. A closer repeats >= n_ticks with only trailing
    whitespace, so an outer four-backtick fence can wrap three-backtick
    examples without inverting.
    """
    stripped = line.lstrip()
    m = _FENCE_LINE_RE.match(stripped)
    if not m:
        return None
    ticks = len(m.group(1))
    lang = m.group(2).strip()
    if lang and len(stripped) > _FENCE_MAX_TAG + ticks:
        # A very long language tag is still a valid opener: keep its leading
        # backtick run so the tail fence isn't mistaken for an opener.
        return ticks, lang[:_FENCE_MAX_TAG]
    return ticks, lang


def _is_fence_line(line: str) -> bool:
    return _fence_line_info(line) is not None


def _logical_fence_lines(text: str) -> list[int]:
    """Character offsets where a fence delimiter line starts in *text*."""
    offsets: list[int] = []
    i = 0
    n = len(text)
    while i < n:
        nl = text.find("\n", i)
        if nl < 0:
            nl = n
        line = text[i:nl]
        if _is_fence_line(line):
            offsets.append(i)
        i = nl + 1
    return offsets


def split_message_chunks(text: str, limit: int | None = None) -> list[str]:
    """Split a long reply into chunks under *limit* characters (prefer newlines).

    When a cut lands inside a Markdown fenced code block, the chunk is closed
    with ``\n``` `` and the next chunk reopens the fence with `` ```<lang>\n ``
    so every piece renders independently in WeChat. All chunks stay <= limit.
    Non-code text keeps the baseline cut-at-newline/space behaviour exactly.
    """
    if limit is None:
        limit = config.message_chunk_chars
    if limit <= 0:
        return [text or ""]
    text = text or ""
    if len(text) <= limit:
        return [text]

    n = len(text)
    fence_lines = _logical_fence_lines(text)
    # Source fence state at each delimiter line index. ````n_ticks```` is the
    # opener's exact backtick count; only a line with >= n_ticks backticks and
    # nothing but whitespace after them closes the block.
    fence_info: dict[int, tuple[int, str]] = {}
    fence_kind: dict[int, str] = {}
    src_ticks = 0
    for off in fence_lines:
        nl = text.find("\n", off)
        line = text[off:nl if nl >= 0 else n]
        ticks, lang = _fence_line_info(line)
        fence_info[off] = (ticks, lang)
        if not src_ticks:
            src_ticks = ticks
            fence_kind[off] = "open"
        elif ticks >= src_ticks and not lang:
            src_ticks = 0
            fence_kind[off] = "close"
        else:
            fence_kind[off] = "inert"  # nested example / too few ticks

    chunks: list[str] = []
    pos = 0
    # Logical fence state after repairs: whether the rendered stream is inside
    # a code block at the current source position, its language tag and ticks.
    logical_open = False
    logical_lang = ""
    logical_ticks = 3
    # Index into fence_lines already consumed.
    fi = 0
    while fi < len(fence_lines) and fence_lines[fi] < pos:
        fi += 1

    while pos < n:
        CLOSE = "\n" + "`" * logical_ticks + " "
        CLOSE_LEN = len(CLOSE)
        prefix = ""
        # chunk_open is the CURRENT chunk's actual open state, distinct from
        # the source stream's: only a chunk that emitted an opener (prefix or
        # source fence) may append a tail closer. A prefix reopens the fence
        # this chunk will close; otherwise the chunk starts outside any fence.
        chunk_open = False
        if logical_open:
            cand = "`" * logical_ticks + logical_lang + "\n"
            if len(cand) + CLOSE_LEN < limit:
                prefix = cand
                chunk_open = True
        budget = limit - len(prefix)
        # Reserve close room when already inside a fence or when a fence line
        # falls inside the upcoming window (it may open a block in this chunk).
        probe_end = min(n, pos + max(1, budget))
        fence_soon = fi < len(fence_lines) and fence_lines[fi] < probe_end
        reserve_close = logical_open or fence_soon
        cut_budget = budget - (CLOSE_LEN if reserve_close else 0)
        if cut_budget < 1:
            cut_budget = 1

        remaining = n - pos
        if remaining <= cut_budget:
            piece = text[pos:]
            if prefix and piece.startswith("\n"):
                piece = piece[1:]
            chunk = prefix + piece
            # Consume any source fence lines inside the final piece.
            while fi < len(fence_lines) and fence_lines[fi] < n:
                off = fence_lines[fi]
                if fence_kind[off] == "open":
                    logical_open = True
                    logical_ticks, logical_lang = fence_info[off]
                    chunk_open = True
                elif fence_kind[off] == "close":
                    logical_open = False
                    logical_lang = ""
                    chunk_open = False
                fi += 1
            CLOSE = "\n" + "`" * logical_ticks + " "
            if chunk_open and len(chunk) + len(CLOSE) <= limit:
                chunk += CLOSE
            chunks.append(chunk)
            break

        window_end = pos + cut_budget
        cut_rel = text.rfind("\n", pos, window_end) - pos
        if cut_rel <= 0 or cut_rel < cut_budget // 3:
            cut_rel = text.rfind(" ", pos, window_end) - pos
        if cut_rel <= 0 or cut_rel < cut_budget // 3:
            cut_rel = cut_budget

        # Consume every source fence line whose offset falls in [pos, cut_end)
        # to update the logical open state.
        cut_end = pos + cut_rel
        # If the cut lands inside a fence delimiter line (off, line_end] with
        # off > pos, move it back to off so the line is never torn apart.
        k = fi
        while k < len(fence_lines) and fence_lines[k] < cut_end:
            koff = fence_lines[k]
            knl = text.find("\n", koff)
            kline_end = knl if knl >= 0 else n
            if koff > pos and koff < cut_end <= kline_end:
                cut_end = koff
                break
            k += 1
        piece = text[pos:cut_end]
        if prefix and piece.startswith("\n"):
            piece = piece[1:]
        chunk = prefix + piece

        while fi < len(fence_lines) and fence_lines[fi] < cut_end:
            off = fence_lines[fi]
            if fence_kind[off] == "open":
                logical_open = True
                logical_ticks, logical_lang = fence_info[off]
                chunk_open = True
            elif fence_kind[off] == "close":
                logical_open = False
                logical_lang = ""
                chunk_open = False
            fi += 1
        CLOSE = "\n" + "`" * logical_ticks + " "

        if chunk_open and len(chunk) + len(CLOSE) <= limit:
            chunks.append(chunk + CLOSE)
        else:
            chunks.append(chunk)
        pos = cut_end

    return [c for c in chunks if c != ""] or [""]


def _process_group_alive(pgid: int) -> bool:
    """True if at least one member of process group *pgid* still exists."""
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True


async def terminate_process(
    process, graceful: bool = True, pgid: int | None = None
) -> None:
    """Terminate a subprocess with Unix process-group or Windows direct kill.

    graceful: SIGTERM → 2s wait → SIGKILL (Unix); kill() (Windows).
    Non-graceful: SIGKILL immediately (Unix); kill() (Windows).

    *pgid* (optional): the pre-recorded process-group id captured at spawn
    time (``start_new_session=True`` → pgid == child pid). When given, the
    group is signalled even after the root process has already exited — a
    background child that survived its parent (ignored SIGTERM, detached
    stdio) would otherwise keep running with no waitable handle. Group
    liveness is checked via ``killpg(pgid, 0)`` so the escalation to
    SIGKILL depends on remaining members, not only on the root's
    returncode.

    The enhanced whole-group wait/escalation applies ONLY on this explicit
    *pgid* path (pig). With ``pgid=None`` the behaviour is exactly the
    pre-pig baseline: derive the group via ``os.getpgid``, wait only on
    the root's returncode, escalate to SIGKILL only when the root is
    still running — agy/codex/dsh/grok callers are untouched.
    """
    if not process or not process.pid:
        return
    try:
        if hasattr(os, "getpgid") and hasattr(os, "killpg"):
            if pgid is None:
                # Baseline semantics for the four legacy backends.
                pgid = os.getpgid(process.pid)
                if graceful:
                    os.killpg(pgid, signal.SIGTERM)
                    logger.info(
                        "Sent SIGTERM to process group %s for graceful lock release",
                        pgid,
                    )
                    for _ in range(20):
                        if process.returncode is not None:
                            break
                        await asyncio.sleep(0.1)
                    if process.returncode is None:
                        os.killpg(pgid, signal.SIGKILL)
                        logger.info(
                            "Sent SIGKILL to process group %s after grace period",
                            pgid,
                        )
                else:
                    os.killpg(pgid, signal.SIGKILL)
            elif graceful:
                try:
                    os.killpg(pgid, signal.SIGTERM)
                    logger.info(
                        "Sent SIGTERM to process group %s for graceful lock release",
                        pgid,
                    )
                except ProcessLookupError:
                    pass
                for _ in range(20):
                    if process.returncode is not None and not _process_group_alive(pgid):
                        break
                    await asyncio.sleep(0.1)
                if process.returncode is None or _process_group_alive(pgid):
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                        logger.info(
                            "Sent SIGKILL to process group %s after grace period",
                            pgid,
                        )
                    except ProcessLookupError:
                        pass
            else:
                # Non-graceful: unconditional group SIGKILL — the root may
                # already be reaped while background children linger.
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        else:
            # Windows: no process groups, kill directly
            process.kill()
            logger.info("Killed process %s directly (non-Unix)", process.pid)
    except (ProcessLookupError, PermissionError, OSError) as e:
        logger.warning("Failed to terminate process: %s", e)
    try:
        await process.wait()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# File-reference stripping for user-visible display text
#
# Shared by dsh / agy runners: CLI stdout may embed ``[name](file:///abs)``,
# ``[name](/abs | ./rel | ../rel)`` links or bare ``file:///abs`` mentions.
# None of those path targets may reach WeChat users — the link display text
# is kept (``[name]``), targets and bare URIs are removed.
# ---------------------------------------------------------------------------

# Bare ``file:///`` mentions inside CLI stdout.
_BARE_FILE_URI_RE = re.compile(r"file:///[^\s)\]}>]+")

# Markdown ``[name](file:///abs | /abs | ./rel | ../rel)`` — allows one level
# of balanced brackets in the display name and one level of balanced
# parentheses in the path (e.g. "report (1).pdf") without greedily spanning
# multiple links on a line.
_FILE_LINK_TARGET_RE = re.compile(
    r"\[((?:[^\[\]]|\[[^\[\]]*\])+)\](?:\((?:file:///|/|\.\.?/)(?:[^()\s]|\([^()\s]*\))+\))"
)
# Looser fallback for the same link shapes (unbalanced leftovers).
_FILE_LINK_TARGET_FALLBACK_RE = re.compile(
    r"\[([^\]]+)\]\((?:file:///|/|\.\.?/)[^)]+\)"
)

# Trailing CJK commentary / punctuation that may be glued to a bare URI match.
_TRAILING_PUNCT_CHARS = "。，！？；、：”’'\"）)]}>》」』〉…,.!?;:"


def _parse_bare_file_uri(raw: str) -> tuple[str, str]:
    """Parse bare file:/// URI and separate trailing CJK commentary / punctuation.

    Returns:
        tuple[str, str]: (clean_file_uri, trailing_kept_text)
    """
    cleaned = raw.rstrip(_TRAILING_PUNCT_CHARS)
    punct = raw[len(cleaned):]
    if cleaned.startswith("file://"):
        full_path = unquote(cleaned[len("file://"):])
        if full_path.startswith("/") and os.path.exists(full_path):
            return cleaned, punct
    last_slash = cleaned.rfind("/")
    cjk_kept = ""
    if last_slash != -1:
        basename = cleaned[last_slash + 1:]
        cjk_m = _ASCII_CJK_TAIL_RE.search(basename)
        if cjk_m:
            cjk_kept = _CJK_TAIL_RE.search(basename).group(0)
            cleaned = cleaned[:-len(cjk_kept)]
    return cleaned, cjk_kept + punct


def _strip_file_links(display: str) -> str:
    """Remove file:/// and absolute/relative link targets from display text
    so server paths never leak to WeChat users."""
    out = _FILE_LINK_TARGET_RE.sub(r"[\1]", display)
    out = _FILE_LINK_TARGET_FALLBACK_RE.sub(r"[\1]", out)

    def _replace_bare(m: re.Match) -> str:
        _, kept = _parse_bare_file_uri(m.group(0))
        return kept

    return _BARE_FILE_URI_RE.sub(_replace_bare, out)


def _is_cli_binary_missing(exc: BaseException, cmd0: str) -> bool:
    """True when *exc* is the ENOENT raised because the CLI binary itself is
    missing — as opposed to cwd/session_dir or any other path inside the try.

    ``asyncio.create_subprocess_exec`` sets ``FileNotFoundError.filename`` to
    the offending path; anything that does not resolve to ``cmd0`` must fall
    through to the generic error branch instead of telling the user the
    assistant is not installed.
    """
    fname = getattr(exc, "filename", None)
    if not fname or not cmd0:
        return False
    try:
        return os.path.abspath(os.fspath(fname)) == os.path.abspath(cmd0)
    except (TypeError, ValueError, OSError):
        return False
