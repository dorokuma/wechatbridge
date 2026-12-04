"""L1 workspace / session-directory primitives split from ``runner_common``.

Owns the ``.workspace`` marker, per-user session dir resolution, dsh private
state dirs, ``path_is_under`` and ``.initialized.<backend>`` flags.
"""

from __future__ import annotations

import os
import stat

from .config import config
from .result import resolve_facade_attr

import logging
logger = logging.getLogger("wechatbridge.runner.workspace")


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


MAX_ADD_DIRS = 16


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

# --- self-resolving facade for monkeypatched runner_common.get_session_dir ---
_ORIG_GET_SESSION_DIR = get_session_dir


def get_session_dir() -> str:  # noqa: F811 - facade wrapper
    """Facade-resolved session dir: honour patches on ``runner_common``."""
    override = resolve_facade_attr(
        "wechatbridge.runner_common", "get_session_dir",
        _ORIG_GET_SESSION_DIR, _ORIG_GET_SESSION_DIR,
    )
    if override is not _ORIG_GET_SESSION_DIR:
        return override()
    return _ORIG_GET_SESSION_DIR()
