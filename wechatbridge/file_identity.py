"""Cross-platform file-identity primitives with zero business dependencies.

Only standard-library modules (``hashlib``, ``os``, ``stat``) are imported so
any layer (``security``, ``inbound_media``, etc.) can depend on this module
without introducing circular imports.
"""

from __future__ import annotations

import hashlib
import os
import stat


def stat_identity(st: os.stat_result) -> tuple[int, int] | None:
    """Return ``(st_dev, st_ino)`` when it uniquely identifies a file, else None.

    POSIX: always returns ``(st.st_dev, st.st_ino)``.
    Windows (``os.name == "nt"``): per [MS-FSCC] 2.4.20 a volume without file
    reference numbers reports ``st_ino == 0`` (and CPython's ``st_dev`` may be
    0 too).  A zero identity would match every file on that volume, so it is
    reported as unknown (``None``) to keep callers fail-safe.
    """
    if os.name == "nt" and (st.st_ino == 0 or st.st_dev == 0):
        return None
    return (st.st_dev, st.st_ino)


def stat_change_sig(st: os.stat_result) -> tuple[int, int, int, int, int]:
    """Cache-freshness signature ``(st_dev, st_ino, st_mtime_ns, st_ctime_ns, st_size)``.

    Never returns ``None``: callers rely on the fixed 5-tuple unpacking
    contract even on Windows volumes with zero file IDs (where mtime/ctime/size
    still participate in change detection).
    """
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)


def is_symlink_or_reparse(path: str) -> bool:
    """True when *path* is a symlink or a Windows junction/reparse point.

    Missing paths return ``False`` (the caller decides whether to create them).
    """
    if os.path.islink(path):
        return True
    if os.name == "nt" and hasattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT"):
        try:
            st = os.lstat(path)
            return bool(
                getattr(st, "st_file_attributes", 0)
                & stat.FILE_ATTRIBUTE_REPARSE_POINT
            )
        except OSError:
            return False
    return False


def entry_identity(
    path: str,
    *,
    dir_fd: int | None = None,
    follow_symlinks: bool = False,
) -> tuple[int, int] | None:
    """Stat *path* (optionally anchored on *dir_fd*) and return :func:`stat_identity`.

    Returns ``None`` on ``OSError`` or when :func:`stat_identity` returns ``None``.
    """
    try:
        if dir_fd is not None:
            st = os.stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
        else:
            st = os.stat(path, follow_symlinks=follow_symlinks)
    except OSError:
        return None
    return stat_identity(st)


def dir_identity_matches(path: str, expect: tuple[int, int] | None) -> bool:
    """True iff *path* is not a symlink/reparse point and resolves to *expect*.

    Returns ``False`` when *expect* is ``None``, *path* is a symlink/reparse
    point, ``os.stat`` fails, or the platform reports a Windows zero identity.
    """
    if expect is None:
        return False
    if is_symlink_or_reparse(path):
        return False
    ident = entry_identity(path, follow_symlinks=False)
    return ident is not None and ident == expect


def sha256_file_chunked(
    path: str,
    chunk: int = 1 << 20,
    max_bytes: int | None = None,
) -> tuple[str, int]:
    """Chunked (O(1)-memory) SHA-256 of an existing file, read-only.

    *max_bytes* bounds the read: at most that many bytes are hashed so an
    externally grown file is never read to EOF.  Returns ``(sha256_hex, total_read)``.
    """
    h = hashlib.sha256()
    total = 0
    with open(path, "rb") as f:
        while max_bytes is None or total < max_bytes:
            want = chunk if max_bytes is None else min(chunk, max_bytes - total)
            buf = f.read(want)
            if not buf:
                break
            h.update(buf)
            total += len(buf)
    return h.hexdigest(), total
