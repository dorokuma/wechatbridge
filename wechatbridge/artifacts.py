"""L3 artifact snapshot and fallback collection (fd-anchored, bounded)."""

from __future__ import annotations

import os
import stat
import time

from .result import resolve_facade_attr
from .workspace import path_is_under
from .security import (
    _SENSITIVE_ARTIFACT_DIR_NAMES,
    is_sensitive_artifact_path,
)
import os as _os_module

import logging
logger = logging.getLogger("wechatbridge.runner.artifacts")
_ORIG_OS = _os_module


_SNAPSHOT_SKIP_DIR_NAMES = frozenset({
    ".codex", ".pig", ".pi", ".git", "__pycache__", "node_modules",
    "venv", ".venv", "cache", ".cache", "recall", "images", "files",
})

# Top-level inbound dirs: skipped ONLY as direct children of the snapshot
# root (nested output dirs like output/videos must NOT be excluded).
_TOP_LEVEL_SKIP_DIR_NAMES = frozenset({"videos"})


_SNAPSHOT_EXCLUDE_TOP_LEVEL_NAMES = frozenset({
    "prefs.json",
    "dsh_memory.jsonl",
    "pig_persona.txt",
})


ARTIFACT_FALLBACK_EXTENSIONS = frozenset({
    ".pdf", ".docx", ".xlsx", ".pptx", ".csv",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg",
    ".zip", ".html",
})


def _snapshot_regular_files(roots: list) -> dict:
    """Snapshot regular files (path, mtime) under allowed roots for fallback scan.

    Enforces limits: <=2000 files, <=200 directories, <=2 seconds. Returns empty
    dict if any limit is exceeded (never partial results); the abort is logged
    at WARNING level (limit kind + dir only, no file names / contents) so a
    skipped turn of artifacts is never completely silent.

    Snapshot keys are ``_os.path.realpath``-normalized so before/after keys agree
    across symlinked parents. Traversal is fd-anchored on POSIX (``O_DIRECTORY |
    O_NOFOLLOW`` + ``_os.scandir(fd)`` + ``_os.stat(name, dir_fd=fd)``) so a
    symlink swapped in at any point is refused — never followed. On platforms
    without dir_fd support it falls back to a path walk retaining the
    ``path_is_under`` guard.
    """
    _os = resolve_facade_attr("wechatbridge.runner_common", "os", os, _ORIG_OS)

    snap = {}
    t_start = time.monotonic()
    file_count = 0
    dir_count = 0
    _MAX_FILES = 2000
    _MAX_DIRS = 200
    _MAX_SCAN_TIME = 2.0
    real_roots = []
    for root in roots:
        try:
            real_root = _os.path.realpath(root)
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
        and _os.stat in _os.supports_dir_fd
        and hasattr(os, "supports_fd")
        and _os.scandir in _os.supports_fd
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
                    nxt = _os.open(
                        comp,
                        _os.O_RDONLY | _os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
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
                    _os.close(fd)
                except OSError:
                    pass

    def _walk_fd(root: str) -> bool:
        """Return True on budget abort (already logged)."""
        nonlocal file_count, dir_count
        try:
            root_fd = _os.open(
                root,
                _os.O_RDONLY | _os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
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
                    with _os.scandir(dfd) as it:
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
                    full = _os.path.join(dpath, name)
                    if is_root and name == ".gemini":
                        # Whitelist chain: .gemini/antigravity-cli/scratch ONLY.
                        scratch_fd = _gemini_scratch_fd(dfd)
                        if scratch_fd is None:
                            continue
                        owned.append(scratch_fd)
                        stack.append((scratch_fd, _os.path.join(full, "antigravity-cli", "scratch"), False))
                        continue
                    if name in _SNAPSHOT_SKIP_DIR_NAMES or name in _SENSITIVE_ARTIFACT_DIR_NAMES:
                        continue
                    if is_root and name in _TOP_LEVEL_SKIP_DIR_NAMES:
                        continue
                    if name.startswith("."):
                        # hidden dirs are not artifact sources; the only allowed
                        # hidden chain is the top-level .gemini handled above.
                        continue
                    try:
                        est = _os.stat(name, dir_fd=dfd, follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISDIR(est.st_mode):
                        try:
                            child_fd = _os.open(
                                name,
                                _os.O_RDONLY | _os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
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
                        snap[_os.path.realpath(full)] = est.st_mtime
                if abort:
                    break
        finally:
            for fd in owned:
                try:
                    _os.close(fd)
                except OSError:
                    pass
        return abort

    def _walk_path(root: str) -> bool:
        """Non-POSIX fallback: old _os.walk path walk with path_is_under guard."""
        nonlocal file_count, dir_count
        try:
            root_real = _os.path.realpath(root)
        except OSError:
            root_real = root
        for dirpath, dirnames, filenames in _os.walk(root, followlinks=False):
            dirnames[:] = [
                d for d in dirnames if d not in _SNAPSHOT_SKIP_DIR_NAMES
            ]
            if os.path.realpath(dirpath) == root_real:
                dirnames[:] = [
                    d for d in dirnames if d not in _TOP_LEVEL_SKIP_DIR_NAMES
                ]
            parts = _os.path.normpath(dirpath).split(_os.sep)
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
                fp = _os.path.join(dirpath, fn)
                try:
                    if not _os.path.isfile(fp) or _os.path.islink(fp):
                        continue
                    if not any(path_is_under(fp, r) for r in real_roots):
                        continue
                    snap[_os.path.realpath(fp)] = _os.path.getmtime(fp)
                except OSError:
                    continue
        return False

    for root in real_roots:
        if not _os.path.isdir(root):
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
    for fp, fmtime in _resolve_snapshot_regular_files([sess_real]).items():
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

# --- facade-aware resolver for runner_common._snapshot_regular_files ---
_ORIG_SNAPSHOT_REGULAR_FILES = _snapshot_regular_files


def _resolve_snapshot_regular_files(roots):
    fn = resolve_facade_attr(
        "wechatbridge.runner_common", "_snapshot_regular_files",
        _ORIG_SNAPSHOT_REGULAR_FILES, _ORIG_SNAPSHOT_REGULAR_FILES,
    )
    return fn(roots)
