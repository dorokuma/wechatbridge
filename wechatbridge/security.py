"""L2 security: Magpie live-key scanning/redaction, credential-byte scanning
with bounded LRU caches, sensitive-artifact/path checks, ``@path`` prompt
sanitising, dangerous-keyword detection and child-env sanitising.

Carries the two-root credential scan (``_host_home()`` + ``expanduser("~")``)
red-line; container globals are mutated in place only.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
import threading
import time
from collections import OrderedDict
from urllib.parse import unquote

from .config import config, host_dsh_home as _ORIG_HOST_DSH_HOME
from .file_identity import stat_change_sig
from .result import resolve_facade_attr
from .workspace import (
    _WORKSPACE_MARKER,
    _workspace_name_valid,
    get_dsh_state_dir,
    path_is_under,
)

import logging
logger = logging.getLogger("wechatbridge.runner.security")


def host_dsh_home() -> str:  # noqa: F811 - facade wrapper
    return resolve_facade_attr(
        "wechatbridge.runner_common", "host_dsh_home",
        _ORIG_HOST_DSH_HOME, _ORIG_HOST_DSH_HOME,
    )()


_ENV_NAME_SPLIT_RE = re.compile(r"[._-]+")


_SENSITIVE_PREFIXES = (
    "TOKEN", "KEY", "SECRET", "PASSWORD",
    "AWS", "GITHUB", "GITLAB", "CREDENTIAL",
)


_SENSITIVE_SEGMENTS = frozenset({
    "TOKEN", "KEY", "SECRET", "PASSWORD", "PASSWD", "PASS", "PWD",
    "AUTH", "CRED", "CREDS", "PRIVATE",
    "CREDENTIAL", "CREDENTIALS", "APIKEY", "API_KEY",
})


_SENSITIVE_SUFFIXES = (
    "_TOKEN", "_KEY", "_SECRET", "_PASSWORD", "_PASSWD",
    "_CREDENTIAL", "_CREDENTIALS", "_APIKEY",
)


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
    "memory.db",
    "memory.db.snapshot",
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
    "memory.db",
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


def _read_ilink_bot_token() -> str:
    """Best-effort read of live bot_token from .ilink_state.json (cached)."""
    state_path = getattr(config, "state_file_path", "") or ""
    if not state_path or not isinstance(state_path, str):
        return ""
    try:
        ss = os.stat(state_path)
    except OSError:
        return ""
    if not stat.S_ISREG(ss.st_mode) or ss.st_size <= 0 or ss.st_size > 256 * 1024:
        return ""
    sig = _stat_sig(ss)
    scan_start_ns = time.time_ns()
    age_ok = _is_cache_safe_age(scan_start_ns, ss)
    hit, val = _ordered_cache_get(_CRED_FILE_CACHE, state_path, _CRED_FILE_CACHE_MAX)
    if hit and val[0] == sig and age_ok:
        data = val[1]
    else:
        try:
            with open(state_path, "rb") as f:
                data = f.read(65536).strip()
                f_sig = _stat_sig(os.fstat(f.fileno()))
        except OSError:
            return ""
        if age_ok and f_sig == sig:
            _ordered_cache_put(
                _CRED_FILE_CACHE, state_path, (sig, data), _CRED_FILE_CACHE_MAX
            )
    try:
        parsed = json.loads(data.decode("utf-8", "ignore"))
    except (ValueError, TypeError):
        return ""
    if isinstance(parsed, dict):
        tok = parsed.get("bot_token")
        if isinstance(tok, str):
            return tok.strip()
    return ""


def _iter_live_magpie_keys() -> list:
    """Distinct live API key / bot token strings (config + env + state), empty filtered out.

    Covers every credential value injected into child processes or held by the
    bridge process (Magpie, embedding/rerank, CODEX_API_KEY, XAI_API_KEY, and
    the iLink bot_token).
    """
    keys = []
    for k in (
        getattr(config, "magpie_api_key", "") or "",
        os.environ.get("WECHATBRIDGE_MAGPIE_API_KEY", "") or "",
        os.environ.get("MAGPIE_API_KEY", "") or "",
        os.environ.get("CODEX_API_KEY", "") or "",
        os.environ.get("XAI_API_KEY", "") or "",
        _read_ilink_bot_token(),
        # v1.19.0: embedding / rerank keys must be redacted by the same
        # text/artifact scanner chain as the Magpie key.
        getattr(config, "gemini_api_key", "") or "",
        os.environ.get("WECHATBRIDGE_GEMINI_API_KEY", "") or "",
        getattr(config, "openai_embed_api_key", "") or "",
        os.environ.get("WECHATBRIDGE_OPENAI_EMBED_API_KEY", "") or "",
        getattr(config, "recall_rerank_api_key", "") or "",
        os.environ.get("WECHATBRIDGE_RECALL_RERANK_API_KEY", "") or "",
    ):
        k = k.strip()
        if k and k not in keys:
            keys.append(k)
    return keys


def _live_secret_in_bytes(data: bytes, keys: list[bytes] | None = None) -> bool:
    """True if *data* contains any live Magpie API key verbatim."""
    if not data:
        return False
    if keys is None:
        keys = [k.encode("utf-8") for k in _iter_live_magpie_keys() if len(k) >= 8]
    for kb in keys:
        if len(kb) >= 8 and kb in data:
            return True
    return False


def _live_key_in_path_names(path: str, keys: list[bytes] | None = None) -> bool:
    """True if the basename or any path segment of *path* contains a live key."""
    if not path:
        return False
    if keys is None:
        keys = [k.encode("utf-8") for k in _iter_live_magpie_keys() if len(k) >= 8]
    if not keys:
        return False
    for part in str(path).replace("\\", "/").split("/"):
        if part and _live_secret_in_bytes(part.encode("utf-8", "replace"), keys=keys):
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


_KEY_SCAN_CHUNK = 1024 * 1024


def _file_contains_live_key(
    path: str, max_bytes: int, keys: list[bytes] | None = None,
) -> bool | None:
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
    if keys is None:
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


_COARSE_CLOCK_GUARD_NS = 20_000_000


_CRED_FILE_CACHE_MAX = 128


_LIVE_KEY_CLEAN_CACHE_MAX = 64


_CAND_CRED_CLEAN_CACHE_MAX = 128


_CRED_CACHE_LOCK = threading.Lock()


_CRED_FILE_CACHE = OrderedDict()  # sf_path -> (sig, secret_bytes)


_LIVE_KEY_CLEAN_CACHE = OrderedDict()  # clean live-key fingerprints


_CAND_CRED_CLEAN_CACHE = OrderedDict()  # clean candidate fingerprints


def _stat_sig(st: os.stat_result) -> tuple[int, int, int, int, int]:
    """Identity+content-change signature used by all three caches."""
    return stat_change_sig(st)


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


_HOST_CRED_REL_PATHS = (
    (".codex", "auth.json"),
    (".grok", "auth.json"),
    (".gemini", "antigravity-cli", "antigravity-oauth-token"),
    (".gemini", "antigravity-oauth-token"),
    (".pig", "agent", "auth.json"),
    (".pig", "agent", "models.json"),
    (".pig", "agent", "settings.json"),
    (".pi", "agent", "auth.json"),
    (".pi", "agent", "models.json"),
    (".pi", "agent", "settings.json"),
)


def _allowed_host_cred_files(token_roots: list[str]) -> frozenset[str]:
    """Return exact canonical host credential file paths allowed as cross-root symlink targets."""
    files: set[str] = set()
    for root in token_roots:
        if not root:
            continue
        try:
            root_abs = os.path.normpath(os.path.abspath(os.path.expanduser(root)))
            root_real = os.path.realpath(root_abs)
        except OSError:
            continue
        bases = (root_abs,) if root_real == root_abs else (root_abs, root_real)
        for rel in _HOST_CRED_REL_PATHS:
            for base in bases:
                if not base:
                    continue
                cand = os.path.normpath(os.path.join(base, *rel))
                files.add(cand)
                try:
                    cand_real = os.path.realpath(cand)
                except OSError:
                    cand_real = ""
                if cand_real:
                    files.add(cand_real)
    return frozenset(files)


def _session_secret_path_allowed(
    sf: str, sess_real: str, allowed_host_files: frozenset[str],
) -> bool:
    """True iff session-scoped *sf* resolves inside *sess_real* or matches an
    exact allowed host credential file (blocking tampered symlinks to host
    non-credential files such as ~/.gemini/antigravity-cli/scratch/*,
    ~/.codex/config.toml, ~/.ssh/*, or /etc/shadow).
    """
    try:
        if not os.path.lexists(sf):
            return True
        sf_real = os.path.realpath(sf)
    except OSError:
        return False
    if sess_real and path_is_under(sf_real, sess_real):
        return True
    return sf_real in allowed_host_files


def _collect_secret_file_paths(sess_real: str) -> list:
    """Collect the credential / state file paths to scan (pure, read-only).

    This is the path-construction half of ``_matches_session_secret_content``
    factored out verbatim so ``redact_sensitive_text`` can reuse the exact same
    dual-root credential set. The ``_host_home()`` + ``expanduser("~")``
    deduplicated roots are a red line and are preserved unchanged.
    """
    secret_files: list = []
    host_home = _host_home()
    # Dual-root (dedup) agy OAuth token + pig/pi credential scan — unchanged.
    token_roots = [host_home]
    env_home = os.path.expanduser("~")
    if env_home and env_home not in token_roots:
        token_roots.append(env_home)
    # Non-secret persona / instruction text files (grok_persona.txt,
    # pig_persona.txt, runtime_prompt.txt, AGENTS.md, GEMINI.md) are blocked
    # by filename/path checks only — never included in content-substring scans,
    # so normal documents sharing phrases with a persona are never false-blocked.
    if sess_real:
        allowed_host_files = _allowed_host_cred_files(token_roots)
        session_candidates = [
            os.path.join(sess_real, ".gemini", "antigravity-cli", "antigravity-oauth-token"),
            os.path.join(sess_real, ".gemini", "antigravity-oauth-token"),
            os.path.join(sess_real, ".grok", "auth.json"),
            os.path.join(sess_real, ".codex", "auth.json"),
            os.path.join(sess_real, "prefs.json"),
            os.path.join(sess_real, ".codex_thread_id"),
            os.path.join(sess_real, ".pig", "agent", "auth.json"),
            os.path.join(sess_real, ".pig", "agent", "models.json"),
            os.path.join(sess_real, ".pig", "agent", "settings.json"),
        ]
        for sf in session_candidates:
            if _session_secret_path_allowed(sf, sess_real, allowed_host_files):
                secret_files.append(sf)
        secret_files.extend(_existing_dsh_session_id_paths())
    secret_files.append(os.path.join(host_dsh_home(), ".credentials.yaml"))
    secret_files.append(os.path.join(host_home, ".grok", "auth.json"))
    secret_files.append(os.path.join(host_home, ".codex", "auth.json"))
    state_path = getattr(config, "state_file_path", "") or ""
    if isinstance(state_path, str) and state_path and state_path not in secret_files:
        secret_files.append(state_path)
    for token_root in token_roots:
        secret_files.append(
            os.path.join(
                token_root, ".gemini", "antigravity-cli", "antigravity-oauth-token"
            )
        )
        secret_files.append(os.path.join(token_root, ".pig", "agent", "auth.json"))
        secret_files.append(os.path.join(token_root, ".pi", "agent", "auth.json"))
    return secret_files


_STRUCTURED_IGNORED_FIELDS = frozenset({
    "type", "token_type", "key_type", "auth_mode", "auth_type",
    "expires_at", "expires_in", "last_refresh", "create_time",
    "provider", "name", "id", "account_id", "user_id", "team_id",
    "principal_id", "principal_type", "oidc_client_id", "oidc_issuer",
    "email", "first_name", "last_name", "profile_image_asset_id",
    "base_url", "baseurl", "model", "effort", "mode", "backend",
})

_STRUCTURED_CRED_FIELDS = frozenset({
    "token", "key", "secret", "password", "passwd", "apikey", "api_key",
    "access_token", "refresh_token", "id_token", "bot_token",
    "oauth_token", "session_token", "client_secret", "private_key",
    "access", "refresh", "cookie", "bearer",
    "openai_api_key", "codex_api_key", "xai_api_key",
    "gemini_api_key", "magpie_api_key",
})

_STRUCTURED_CRED_SUFFIXES = (
    "_token", "_key", "_secret", "_password", "_passwd",
    "_apikey", "_credential", "_credentials",
)

_STRUCTURED_IGNORED_VALUES = frozenset({
    "bearer", "chatgpt", "oauth", "oauth2", "api_key", "apikey",
    "default", "unknown", "none", "null", "true", "false",
})


def _is_structured_secret_key(key: str) -> bool:
    kl = (key or "").strip().lower()
    if not kl or kl in _STRUCTURED_IGNORED_FIELDS:
        return False
    if kl in _STRUCTURED_CRED_FIELDS:
        return True
    return kl.endswith(_STRUCTURED_CRED_SUFFIXES)


def _walk_structured_secrets(obj, out: list[str], *, depth: int = 0) -> None:
    if depth > 8:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, str):
                sv = v.strip()
                if (
                    _is_structured_secret_key(str(k))
                    and len(sv) >= 6
                    and not sv.startswith("$")
                    and sv.lower() not in _STRUCTURED_IGNORED_VALUES
                ):
                    out.append(sv)
            elif isinstance(v, (dict, list)):
                _walk_structured_secrets(v, out, depth=depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, (dict, list)):
                _walk_structured_secrets(item, out, depth=depth + 1)


def _extract_secret_tokens_from_bytes(sf: str, data: bytes) -> list[str]:
    """Extract verbatim content + structured secret field values from a credential file."""
    if not data:
        return []
    values: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        if len(val) >= 6 and val not in seen:
            seen.add(val)
            values.append(val)

    decoded = data.decode("utf-8", "ignore").strip()
    if decoded:
        _add(decoded)

    base = os.path.basename(sf).lower()
    state_path = getattr(config, "state_file_path", "") or ""
    is_state_file = bool(state_path and sf == state_path) or base in (".ilink_state.json", "ilink_state.json")
    is_agy_oauth = base == "antigravity-oauth-token" or base.startswith("antigravity-oauth-token.")
    is_json_cred = (
        base in ("auth.json", "prefs.json", "credentials.json", "models.json", "settings.json")
        or is_state_file
        or is_agy_oauth
    )
    is_yaml_cred = base in (".credentials.yaml", "credentials.yaml", "credentials.yml") or base.endswith((".yaml", ".yml"))

    parsed = None
    if is_json_cred:
        try:
            parsed = json.loads(decoded)
        except (ValueError, TypeError):
            parsed = None
    elif is_yaml_cred:
        try:
            import yaml
            parsed = yaml.safe_load(decoded)
        except Exception:
            parsed = None

    if parsed is not None:
        extracted: list[str] = []
        _walk_structured_secrets(parsed, extracted)
        for v in extracted:
            _add(v)
    return values


def redact_sensitive_text(text: str, session_dir: str = "") -> str:
    """Redact live keys, structured secret fields and verbatim credential bytes from free text.

    Reuses the exact same credential file set / ``_CRED_FILE_CACHE`` as the
    artifact scanner, plus ``_sanitize_prompt_at_paths`` to neutralise ``@``
    mentions of sensitive artifacts. Best-effort: a redaction failure must never
    crash the ingest path.
    """
    if not text:
        return text
    out = _redact_live_key(text)
    sess_real = ""
    if session_dir:
        try:
            sess_real = os.path.realpath(session_dir)
        except OSError:
            sess_real = ""
    try:
        scan_start_ns = time.time_ns()
        redact_items: list[str] = []
        seen_items: set[str] = set()
        for sf in _collect_secret_file_paths(sess_real):
            try:
                ss = os.stat(sf)
            except OSError:
                continue
            if not stat.S_ISREG(ss.st_mode) or ss.st_size <= 0 or ss.st_size > 256 * 1024:
                continue
            sig = _stat_sig(ss)
            age_ok = _is_cache_safe_age(scan_start_ns, ss)
            hit, val = _ordered_cache_get(_CRED_FILE_CACHE, sf, _CRED_FILE_CACHE_MAX)
            if hit and val[0] == sig and age_ok:
                data = val[1]
            else:
                try:
                    with open(sf, "rb") as f:
                        data = f.read(65536).strip()
                        f_sig = _stat_sig(os.fstat(f.fileno()))
                except OSError:
                    continue
                if age_ok and f_sig == sig:
                    _ordered_cache_put(
                        _CRED_FILE_CACHE, sf, (sig, data), _CRED_FILE_CACHE_MAX
                    )
            for tok in _extract_secret_tokens_from_bytes(sf, data):
                if tok not in seen_items:
                    seen_items.add(tok)
                    redact_items.append(tok)
        redact_items.sort(key=len, reverse=True)
        for tok in redact_items:
            if tok in out:
                out = out.replace(tok, "[REDACTED]")
    except Exception:
        pass
    try:
        out = _sanitize_prompt_at_paths(out, session_dir or os.getcwd())
    except Exception:
        pass
    return out


def _build_secret_scan_ctx(session_dir: str) -> dict:
    """Precompute per-call live keys and session realpath for batch @path checks."""
    sess_real = ""
    if session_dir:
        try:
            sess_real = os.path.realpath(session_dir)
        except OSError:
            sess_real = ""
    keys = [k.encode("utf-8") for k in _iter_live_magpie_keys() if len(k) >= 8]
    keys_sha = hashlib.sha256(b"\x00".join(sorted(keys))).digest()
    key_scan_cap = max(int(getattr(config, "max_outbound_file_bytes", 0) or 0), 1)
    return {
        "sess_real": sess_real,
        "keys": keys,
        "keys_sha": keys_sha,
        "key_scan_cap": key_scan_cap,
        "sf_loaded": False,
        "sf_sig_list": [],
        "sf_read": [],
        "sf_stat_failed": False,
        "cred_set_digest": b"",
        "cred_bytes": {},
    }


def _matches_session_secret_content(
    candidate_real: str, sess_real: str, _scan_ctx: dict | None = None,
) -> bool:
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
    keys = _scan_ctx["keys"] if _scan_ctx is not None else [
        k.encode("utf-8") for k in _iter_live_magpie_keys() if len(k) >= 8
    ]
    if _live_key_in_path_names(candidate_real, keys=keys):
        return True

    scan_start_ns = time.time_ns()
    try:
        st = os.lstat(candidate_real)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
            return False
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        # Non-ENOENT/ENOTDIR errors (e.g. EMFILE, EACCES) fail closed.
        return True
    cand_sig = _stat_sig(st)
    cache_safe = _is_cache_safe_age(scan_start_ns, st)

    # In-memory env-key byte scan: under User=root the model can run
    # ``echo $MAGPIE_API_KEY > out.txt`` — a candidate file containing the
    # live key verbatim must be blocked even though the key never sits in
    # a credential file on disk. Unlike the whole-file copy check below,
    # this is NOT bounded by the 256KiB budget: artifacts up to the
    # outbound send cap (~100MiB) are scanned in chunks with an overlap
    # window so a key at a chunk boundary cannot slip through.
    if _scan_ctx is not None:
        key_scan_cap = _scan_ctx["key_scan_cap"]
        keys_sha = _scan_ctx["keys_sha"]
    else:
        key_scan_cap = max(int(getattr(config, "max_outbound_file_bytes", 0) or 0), 1)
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
                lk_dirty = _file_contains_live_key(candidate_real, key_scan_cap, keys=keys)
                if lk_dirty is not False:
                    # True (key found) or None (OSError read failure): fail closed, never cache.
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
            if _file_contains_live_key(candidate_real, key_scan_cap, keys=keys) is not False:
                return True

    if st.st_size > 256 * 1024:
        # Whole-file verbatim copy check keeps its historical 256KiB budget.
        return False

    cred_read_failed = False
    if _scan_ctx is not None:
        if not _scan_ctx["sf_loaded"]:
            secret_files = _collect_secret_file_paths(sess_real)
            sf_sig_list = []
            sf_read = []
            sf_stat_failed = False
            for sf in secret_files:
                try:
                    ss = os.stat(sf)
                except (FileNotFoundError, NotADirectoryError):
                    continue
                except OSError:
                    sf_stat_failed = True
                    continue
                if not stat.S_ISREG(ss.st_mode) or ss.st_size <= 0:
                    continue
                sf_sig_list.append((sf, *_stat_sig(ss)))
                sf_read.append((sf, ss))
            _scan_ctx["sf_sig_list"] = sf_sig_list
            _scan_ctx["sf_read"] = sf_read
            _scan_ctx["sf_stat_failed"] = sf_stat_failed
            _scan_ctx["cred_set_digest"] = (
                hashlib.sha256(repr(sorted(sf_sig_list)).encode("utf-8", "replace")).digest()
                if sf_sig_list else b""
            )
            _scan_ctx["sf_loaded"] = True
        sf_sig_list = _scan_ctx["sf_sig_list"]
        sf_read = _scan_ctx["sf_read"]
        if _scan_ctx.get("sf_stat_failed"):
            cred_read_failed = True
        if not sf_sig_list:
            return cred_read_failed
        cred_set_digest = _scan_ctx["cred_set_digest"]
    else:
        secret_files = _collect_secret_file_paths(sess_real)
        # Resolve the ACTUAL existing credential set and its content digest. Any
        # host/session credential rotation, addition or removal changes this digest
        # and invalidates the whole-file clean cache immediately. All stat/read and
        # sha256 work happens OUTSIDE the cache lock.
        sf_sig_list = []
        sf_read = []
        for sf in secret_files:
            try:
                ss = os.stat(sf)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                cred_read_failed = True
                continue
            if not stat.S_ISREG(ss.st_mode) or ss.st_size <= 0:
                continue
            sf_sig_list.append((sf, *_stat_sig(ss)))
            sf_read.append((sf, ss))
        if not sf_sig_list:
            return cred_read_failed
        cred_set_digest = hashlib.sha256(
            repr(sorted(sf_sig_list)).encode("utf-8", "replace")
        ).digest()

    csc_key = (candidate_real, *cand_sig, cred_set_digest)
    if cache_safe and not cred_read_failed:
        hit, _ = _ordered_cache_get(
            _CAND_CRED_CLEAN_CACHE, csc_key, _CAND_CRED_CLEAN_CACHE_MAX
        )
        if hit:
            return False

    # Read/refresh credential bytes with a bounded per-file memory cache. Only
    # the OrderedDict mutation is under the lock; disk I/O is outside it.

    def _secret_bytes(sf: str, ss: os.stat_result) -> bytes:
        nonlocal cred_read_failed
        if _scan_ctx is not None and sf in _scan_ctx["cred_bytes"]:
            return _scan_ctx["cred_bytes"][sf]
        sig = _stat_sig(ss)
        hit, val = _ordered_cache_get(_CRED_FILE_CACHE, sf, _CRED_FILE_CACHE_MAX)
        age_ok = _is_cache_safe_age(scan_start_ns, ss)
        if hit and val[0] == sig and age_ok:
            if _scan_ctx is not None:
                _scan_ctx["cred_bytes"][sf] = val[1]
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
                if _scan_ctx is not None:
                    _scan_ctx["cred_bytes"][sf] = data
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
                # Candidate read failed — fail closed and never write clean cache.
                return True
        if secret_data in cand_bytes:
            return True
        for tok in _extract_secret_tokens_from_bytes(sf, secret_data):
            tok_bytes = tok.encode("utf-8", "ignore")
            if len(tok_bytes) >= 6 and tok_bytes in cand_bytes:
                return True

    if cred_read_failed:
        # At least one credential file failed to read this pass — fail closed.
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


def _is_sensitive_artifact_path_impl(
    path: str, session_dir: str, scan_ctx: dict | None = None,
) -> bool:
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

    if scan_ctx is not None:
        sess_real = scan_ctx["sess_real"]
    else:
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

    if _matches_session_secret_content(real, sess_real, _scan_ctx=scan_ctx):
        return True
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
    return _is_sensitive_artifact_path_impl(path, session_dir)


_AT_TOKEN_RE = re.compile(r"@([^\s@。，！？；、：”’'\"）)\]\}>》」』〉…]+)")


_AT_TRAILING_PUNCT = ".,!?;:)>]}'\""


def _write_persona_atomic(path: str, content: bytes) -> None:
    """Replace a persona with an exclusive private inode, never opening it.

    Pin the parent with O_NOFOLLOW on capable POSIX platforms. Otherwise
    lstat rejects linked parents/entries before a same-directory path replace;
    this fallback cannot pin the parent against concurrent replacement.
    """
    parent, name = os.path.split(path)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    directory = getattr(os, "O_DIRECTORY", 0)
    supports_dir_fd = getattr(os, "supports_dir_fd", set())
    can_pin = (
        nofollow and directory
        and {os.open, os.stat, os.unlink, os.rename} <= supports_dir_fd
        and os.stat in getattr(os, "supports_follow_symlinks", set())
    )
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    tmp = ".tmp_persona_" + os.urandom(16).hex()
    dir_fd = None
    if can_pin:
        # A bare filename (no directory part) splits to parent="" -- pin the
        # current directory instead of failing on the empty path.
        dir_fd = os.open(parent or os.curdir, os.O_RDONLY | directory | nofollow)
    else:
        parent = os.path.abspath(parent or os.curdir)
        parent_st = os.lstat(parent)
        if (not stat.S_ISDIR(parent_st.st_mode)
                or getattr(parent_st, "st_file_attributes", 0) & reparse):
            raise OSError("Refusing linked or non-directory persona parent")
        tmp = os.path.join(parent, tmp)
    destination = name if dir_fd is not None else os.path.join(parent, name)
    entry_kwargs = {"dir_fd": dir_fd} if dir_fd is not None else {}
    replace_kwargs = {"src_dir_fd": dir_fd, "dst_dir_fd": dir_fd} if dir_fd is not None else {}
    created = False
    try:
        try:
            st = (os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                  if dir_fd is not None else os.lstat(destination))
        except FileNotFoundError:
            st = None
        if st is not None and (not stat.S_ISREG(st.st_mode) or st.st_nlink > 1
                               or getattr(st, "st_file_attributes", 0) & reparse):
            raise OSError("Refusing linked or non-regular persona")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow
                     | getattr(os, "O_BINARY", 0),
                     0o600, **entry_kwargs)
        created = True
        with os.fdopen(fd, "wb") as f:
            f.write(content)
        os.replace(tmp, destination, **replace_kwargs)
        created = False
    finally:
        try:
            if created:
                os.unlink(tmp, **entry_kwargs)
        finally:
            if dir_fd is not None:
                os.close(dir_fd)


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
    if "@" not in prompt:
        return prompt

    allowed_roots = [session_dir]
    if extra_roots:
        allowed_roots.extend(r for r in extra_roots if r)

    scan_ctx = _build_secret_scan_ctx(session_dir)
    seen: dict[str, str] = {}

    def _eval_token(m: re.Match) -> str:
        raw_token = m.group(1)
        clean_token = raw_token.rstrip(_AT_TRAILING_PUNCT)
        trailing_punct = raw_token[len(clean_token):]

        candidate = unquote(clean_token).replace("\\", "/")
        # Never pass NUL or a still-encoded token to a CLI that may decode it
        # again (e.g. %252e%252e); validation must see the final path meaning.
        if "\x00" in candidate or re.search(r"%[0-9a-fA-F]{2}", candidate):
            return "[blocked-path]" + trailing_punct
        is_candidate = (
            candidate.startswith(("/", "./", "../", "~/", "."))
            or candidate == "~"
            or "://" in candidate
            or candidate.lower().startswith("file:")
            or "/" in candidate
        )
        if not is_candidate:
            # Bare @token without slash: block if it targets a sensitive file
            # or an existing symlink/hardlink in session_dir that escapes
            if session_dir and candidate:
                local_cand = os.path.join(session_dir, candidate)
                if _is_sensitive_artifact_path_impl(local_cand, session_dir, scan_ctx):
                    return "[blocked-path]" + trailing_punct
                try:
                    if os.path.lexists(local_cand):
                        if not path_is_under(local_cand, session_dir):
                            return "[blocked-path]" + trailing_punct
                        real_cand = os.path.realpath(local_cand)
                        if os.path.lexists(real_cand):
                            st = os.lstat(real_cand)
                            if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
                                return "[blocked-path]" + trailing_punct
                except OSError:
                    return "[blocked-path]" + trailing_punct
            return m.group(0)

        p = candidate
        if p.lower().startswith("file://"):
            p = p[len("file://"):]
            # file:///absolute has an empty authority; file://host/... must
            # not be mistaken for a session-relative path.
            if not p.startswith("/"):
                return "[blocked-path]" + trailing_punct
        elif p.lower().startswith("file:"):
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
            if p != session_dir and _is_sensitive_artifact_path_impl(target_path, session_dir, scan_ctx):
                return "[blocked-path]" + trailing_punct
            try:
                if os.path.lexists(target_path):
                    real_target = os.path.realpath(target_path)
                    if os.path.lexists(real_target):
                        st = os.lstat(real_target)
                        if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
                            return "[blocked-path]" + trailing_punct
            except OSError:
                return "[blocked-path]" + trailing_punct
            if is_tilde:
                return "@" + target_path + trailing_punct
            return m.group(0)
        return "[blocked-path]" + trailing_punct

    def _replace(m: re.Match) -> str:
        full_match = m.group(0)
        cached = seen.get(full_match)
        if cached is not None:
            return cached
        try:
            res = _eval_token(m)
        except ValueError:
            # Invalid decoded filesystem paths fail closed, not out of the
            # message handler (notably unquote(%00) on stricter platforms).
            res = "[blocked-path]"
        seen[full_match] = res
        return res

    return _AT_TOKEN_RE.sub(_replace, prompt)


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
