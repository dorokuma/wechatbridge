"""L2 session cleanup: 7d temporary roots and 30d per-unit history TTL,
plus the pig active-session refcount registry and per-session clean locks.

Contains red-line anchors 4 and 5; container globals are the *same* objects
re-exported by ``runner_common``.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import threading
import time

from .config import config, host_dsh_home as _ORIG_HOST_DSH_HOME, is_dsh_home_explicit
from .result import resolve_facade_attr
from .workspace import (
    _workspace_child_names,
    get_dsh_private_dir,
    get_dsh_state_dir,
    get_session_dir,
)

import logging
logger = logging.getLogger("wechatbridge.runner.cleanup")


def host_dsh_home() -> str:  # noqa: F811 - facade wrapper
    return resolve_facade_attr(
        "wechatbridge.runner_common", "host_dsh_home",
        _ORIG_HOST_DSH_HOME, _ORIG_HOST_DSH_HOME,
    )()


_SESSION_TEMP_REL_DIRS = (
    "images",
    "files",
    "videos",
    "recall",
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


_SESSION_TEMP_PIG_REL_DIRS = frozenset({
    os.path.join(".pig", "agent", "logs"),
    os.path.join(".pig", "logs"),
    os.path.join(".pig", "cache"),
})

# ``videos/`` holds pre-existing user files too: the TTL sweep only deletes
# files the bridge itself generated — the fixed ``vid_`` prefix from
# ``inbound_media.VIDEO_FILE_PREFIX`` + exactly 12 lowercase hex chars
# (``uuid.uuid4().hex[:12]``) + a sniffed video extension or the ``.part``
# temp suffix.  Everything else (a user's ``old.mp4``, ``vid_family.mp4``,
# symlinks, subdirectories) survives.  The full-match regex below is the
# single ownership filter — do not loosen it to a bare ``vid_*`` prefix.
_VIDEO_BRIDGE_RE = re.compile(
    r"^vid_[0-9a-f]{12}\.(?:mp4|webm|mkv|mov|part)$"
)


def _is_bridge_generated_video(name: str) -> bool:
    """True only for exact bridge-generated video file names under ``videos/``.

    Must match ``vid_<12 lowercase hex>.<mp4|webm|mkv|mov|part>`` exactly —
    the naming scheme emitted by ``download_and_save_video``.  Anything else
    (a user's ``old.mp4``, ``vid_family.mp4``, an upper-case or wrong-length
    id, a directory/link name) is not bridge-owned and must survive cleanup.
    """
    return bool(_VIDEO_BRIDGE_RE.fullmatch(name))


def _part_cutoff(cutoff: float) -> float:
    """Floor the ``.part`` deletion cutoff to a 10-minute grace window.

    Even with retention_days=0 (cutoff == now), a freshly created ``.part``
    that is not YET in the in-process active registry (e.g. created by another
    worker process) must not be deleted mid-write; 10 minutes is well beyond
    any single download's start/commit gap while still reclaiming truly stale
    temps.  Active parts of THIS process are always skipped via
    ``is_active_part`` regardless of mtime.
    """
    return min(cutoff, time.time() - 600)


def _is_active_part(path: str) -> bool:
    """Shared active-``.part`` registry (leaf module, no import cycle)."""
    return config.is_active_part(path)


def _sweep_videos_fd(root: str, cutoff: float,
                     videos_fd: int | None) -> int:
    """Sweep bridge-generated videos given an ALREADY-OPEN videos fd (or None).

    Shared worker for :func:`_remove_old_bridge_videos` (opens its own fd)
    and :func:`_remove_old_bridge_videos_anchored` (hands down a fd opened via
    a verified base→user→videos chain).  All per-name rules live here once.
    """
    removed = 0
    part_cutoff = _part_cutoff(cutoff)
    try:
        if videos_fd is not None:
            names = os.listdir(videos_fd)
        else:
            names = os.listdir(root)
        for name in names:
            if not _is_bridge_generated_video(name):
                # Not bridge-owned: never lstat/delete, never follow a link.
                continue
            is_part = name.endswith(".part")
            if is_part and _is_active_part(os.path.join(root, name)):
                # A live download still holds this temp fd open — deleting its
                # directory entry mid-write would break the final replace.
                continue
            this_cutoff = part_cutoff if is_part else cutoff
            try:
                if videos_fd is not None:
                    # lstat has no dir_fd; stat(..., follow_symlinks=False) is
                    # the exact non-following equivalent anchored on videos_fd.
                    st = os.stat(name, dir_fd=videos_fd, follow_symlinks=False)
                    if not stat.S_ISREG(st.st_mode) or st.st_mtime >= this_cutoff:
                        continue
                    os.unlink(name, dir_fd=videos_fd)
                else:
                    path = os.path.join(root, name)
                    st = os.lstat(path)
                    if not stat.S_ISREG(st.st_mode) or st.st_mtime >= this_cutoff:
                        continue
                    os.unlink(path)
                removed += 1
                logger.info("Session cleanup: removed %s", os.path.join(root, name))
            except FileNotFoundError:
                # Raced with another cleaner / process.
                continue
            except OSError as e:
                logger.warning("Session cleanup failed %s: %s", os.path.join(root, name), e)
    except OSError as e:
        logger.warning("Session cleanup videos list failed %s: %s", root, e)
    return removed


def _use_videos_dir_fd() -> bool:
    """True when POSIX dir_fd anchoring is available for the videos sweep."""
    return (
        os.name == "posix"
        and hasattr(os, "O_DIRECTORY")
        and hasattr(os, "O_NOFOLLOW")
        and os.unlink in os.supports_dir_fd
        and os.stat in os.supports_dir_fd
    )


def _remove_old_bridge_videos(root: str, cutoff: float) -> int:
    """TTL-clean bridge-generated files directly under one ``videos/`` root.

    Opens its OWN videos fd (used by direct callers/tests).  A symlinked root
    is refused.  On Windows / no-dir_fd platforms a non-following path scan
    is used instead.  Hard rules: top level only; exact bridge names; regular
    files only (no symlink unlink); active ``.part`` files are never touched.
    """
    if os.path.islink(root):
        logger.warning("Session cleanup: refusing symlinked videos root %s", root)
        return 0
    if not os.path.isdir(root):
        return 0
    videos_fd: int | None = None
    if _use_videos_dir_fd():
        try:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            videos_fd = os.open(root, flags)
        except OSError as e:
            logger.warning("Session cleanup: cannot open videos root %s: %s", root, e)
            return 0
    try:
        return _sweep_videos_fd(root, cutoff, videos_fd)
    finally:
        if videos_fd is not None:
            os.close(videos_fd)


def _is_reparse_dir(path: str) -> bool:
    """Windows junction/reparse detection for cleanup (never follow into it)."""
    if os.path.islink(path):
        return True
    if os.name == "nt" and hasattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT"):
        try:
            return bool(os.lstat(path).st_file_attributes &
                        stat.FILE_ATTRIBUTE_REPARSE_POINT)
        except (OSError, AttributeError):
            return False
    return False


def _remove_old_bridge_videos_anchored(
    base: str, user_name: str, cutoff: float,
) -> int:
    """M2: open base→user→videos as a relative fd CHAIN from verified base.

    Never hands a pre-joined ``user_dir/videos`` string to ``os.open`` (which
    would only anchor the LAST component): each level is opened relative to
    the previously verified fd, so a swapped intermediate directory cannot
    retarget the sweep onto a foreign tree.  All three fds are held for the
    whole sweep and closed in ``finally``.  Windows / no-dir_fd still refuses
    symlinks and directory junctions, then uses a path-based sweep.
    """
    user_dir = os.path.join(base, user_name)
    videos_dir = os.path.join(user_dir, "videos")
    if not _use_videos_dir_fd():
        # Windows / no-dir_fd: refuse symlinks and junctions at every level.
        if _is_reparse_dir(user_dir) or _is_reparse_dir(videos_dir):
            logger.warning("Session cleanup: refusing link/junction in %s", videos_dir)
            return 0
        if not os.path.isdir(videos_dir):
            return 0
        return _sweep_videos_fd(videos_dir, cutoff, None)

    base_fd = user_fd = videos_fd = None
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        base_fd = os.open(base, flags)
        user_fd = os.open(user_name, flags, dir_fd=base_fd)
        try:
            videos_fd = os.open("videos", flags, dir_fd=user_fd)
        except FileNotFoundError:
            return 0  # no videos dir yet — nothing to clean
        return _sweep_videos_fd(videos_dir, cutoff, videos_fd)
    except OSError as e:
        logger.warning("Session cleanup: cannot anchor videos sweep %s: %s",
                       videos_dir, e)
        return 0
    finally:
        for fd in (videos_fd, user_fd, base_fd):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass


_HISTORY_CONVERSATIONS_REL = os.path.join(
    ".gemini", "antigravity-cli", "conversations"
)


_HISTORY_BRAIN_REL = os.path.join(".gemini", "antigravity-cli", "brain")


_HISTORY_KNOWLEDGE_REL = os.path.join(".gemini", "antigravity-cli", "knowledge")


_HISTORY_GROK_SESSIONS_REL = os.path.join(".grok", "sessions")


_HISTORY_CODEX_SESSIONS_REL = os.path.join(".codex", "sessions")


_HISTORY_PIG_SESSIONS_REL = os.path.join(".pig", "agent", "sessions")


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
    if os.path.islink(root):
        # The cleaning root itself is a symlink: skip entirely, never walk
        # into (or unlink through) the link target outside the session.
        logger.warning("Session cleanup: refusing symlinked temp root %s", root)
        return 0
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


_ACTIVE_PIG_LOCK = threading.Lock()


_ACTIVE_PIG_SESSIONS: dict = {}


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
    with _resolve_pig_clean_lock(sessions_root):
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
    lock = _resolve_pig_clean_lock(sessions_root)
    with lock:
        # Re-check inside the lock: registration (or another cleaner)
        # may have landed between the isdir gate and lock acquisition.
        if not os.path.isdir(sessions_root):
            return 0
        if _resolve_pig_root_active(sessions_root):
            return 0
        if _pig_sessions_tree_untrusted(
            sessions_root, user_dir=_pig_sessions_user_dir(sessions_root)
        ):
            logger.warning(
                "Session cleanup: refusing pig sessions tree with "
                "symlink/escape ancestor: %s", sessions_root,
            )
            return 0
        return _resolve_clean_pig_locked(sessions_root, cutoff)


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
                if os.path.islink(user_dir):
                    # A symlinked user dir retargets every temp-root delete
                    # onto the link target outside session_base_dir: skip.
                    logger.warning("Session cleanup: refusing symlinked user dir %s", user_dir)
                    continue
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
                    if rel == "videos":
                        # videos/ may contain pre-existing user files: only the
                        # bridge-generated vid_*.{ext|.part} files are TTL-managed.
                        # M2: anchor base→user→videos as a relative fd chain.
                        removed += _remove_old_bridge_videos_anchored(
                            base, name, temp_cutoff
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

# --- facade-aware resolvers for symbols patched on runner_common facade ---
_ORIG_PIG_CLEAN_LOCK = _pig_session_clean_lock
_ORIG_PIG_ROOT_ACTIVE = _pig_session_root_active
_ORIG_CLEAN_PIG_SESSIONS_LOCKED = _clean_pig_sessions_locked


def _resolve_pig_clean_lock(root):
    fn = resolve_facade_attr(
        "wechatbridge.runner_common", "_pig_session_clean_lock",
        _ORIG_PIG_CLEAN_LOCK, _ORIG_PIG_CLEAN_LOCK,
    )
    return fn(root)


def _resolve_pig_root_active(root):
    fn = resolve_facade_attr(
        "wechatbridge.runner_common", "_pig_session_root_active",
        _ORIG_PIG_ROOT_ACTIVE, _ORIG_PIG_ROOT_ACTIVE,
    )
    return fn(root)


def _resolve_clean_pig_locked(root, cutoff):
    fn = resolve_facade_attr(
        "wechatbridge.runner_common", "_clean_pig_sessions_locked",
        _ORIG_CLEAN_PIG_SESSIONS_LOCKED, _ORIG_CLEAN_PIG_SESSIONS_LOCKED,
    )
    return fn(root, cutoff)
