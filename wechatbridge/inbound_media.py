"""Unified inbound media pipeline (L5, Commit 4).

Combines the previously duplicated single-message and batch paths into one
implementation of: message part parsing, media validation, CDN download +
AES decrypt, worker-thread disk write with a single-pass sha256/length
calculation (seam 2), ``@path`` sanitisation, quote-block composition and
prompt assembly.

F10: :class:`PreparedTurn` is the discriminator that carries the validated
prompt or an error card: ``_process_message_body`` only calls ``gate_and_run``
when ``prepared.prompt is not None``; an error card is carried in
``error_card`` and never handed to the model as a prompt.

``download_media_batch`` keeps ``Semaphore(3)`` + ``except BaseException:``
cancel/gather draining (cancellation safety for relogin).  ``_active_run.in_reply_phase``
stays in ``main`` (S12).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import stat
import uuid
from dataclasses import dataclass, field

from .config import config
from .formatting import format_error
from .ilink import ILinkClient
from .media import MediaItem
from .result import resolve_facade_attr
from .runner_common import load_prefs, validate_add_dir
from .security import _sanitize_prompt_at_paths
from .workspace import MAX_ADD_DIRS, get_session_dir

logger = logging.getLogger("wechatbridge")

_BATCH_MEDIA_DOWNLOAD_CONCURRENCY = 3

# Active ``.part`` registry lives in :mod:`config` (a leaf module) so both
# this writer and the TTL sweeper can share it without an import cycle.
_register_active_part = config.register_active_part
_unregister_active_part = config.unregister_active_part
is_active_part = config.is_active_part

_DISPLAY_FILENAME_STRIP_CHARS = frozenset(
    "@＠\ufeff\u061c"
    + "".join(chr(c) for c in range(0x200B, 0x2010))
    + "".join(chr(c) for c in range(0x202A, 0x202F))
    + "".join(chr(c) for c in range(0x2066, 0x206A))
)


def sanitize_display_filename(raw_name: str) -> str:
    """Strip control chars / '@' equivalents from a user-supplied filename."""
    if not raw_name:
        return ""
    out = []
    for ch in str(raw_name):
        if (
            ch in _DISPLAY_FILENAME_STRIP_CHARS
            or ord(ch) < 0x20
            or ord(ch) == 0x7F
        ):
            continue
        out.append(ch)
    return "".join(out).strip()[:80]


def detect_image_ext(data: bytes) -> str:
    """Detect image file extension from magic bytes."""
    if data[:4] == b"\x89PNG":
        return "png"
    if data[:2] == b"\xff\xd8":
        return "jpg"
    if data[:4] in (b"GIF8",):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return "bin"


def _write_and_hash(save_path: str, data: bytes) -> tuple[str, int]:
    """Write *data* once in a worker thread; return (sha256_hex, len)."""
    h = hashlib.sha256()
    with open(save_path, "wb") as f:
        h.update(data)
        f.write(data)
    return h.hexdigest(), len(data)


def _sha256_file_chunked(
    path: str, chunk: int = 1 << 20, max_bytes: int | None = None
) -> tuple[str, int]:
    """Chunked (O(1)-memory) SHA-256 of an existing file, read-only.

    Used by the Windows post-commit integrity check: the delivered file's
    CONTENT must equal what the streaming decryptor wrote, because Windows
    has no inode anchor (see ``download_and_save_video``).

    *max_bytes* bounds the read: at most that many bytes are hashed, so an
    externally GROWN file is never read to EOF.  The caller passes
    ``nbytes + 1`` (one byte past the expected length already proves the size
    is wrong) and verifies the returned byte COUNT as well as the digest.
    Returns ``(sha256_hex, total_read)``.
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


def _write_inbound_bytes(save_path: str, data: bytes) -> None:
    """Legacy worker-thread helper (re-exported for compatibility)."""
    with open(save_path, "wb") as f:
        f.write(data)


# Bounded window for EBML DocType parsing (DocType lives near the head of
# every real EBML file; anything beyond this window is not trusted).
_EBML_DOCTYPE_WINDOW = 4096

# EBML element ID of the DocType element, as it appears ON THE WIRE
# (the two raw bytes 0x42 0x82).  Element IDs are compared as raw wire bytes
# (marker bit included) per the EBML spec — the marker-stripped VINT value
# would be 0x282, so a value comparison would miss every real DocType.
_EBML_DOC_TYPE_ID_BYTES = b"\x42\x82"


def _parse_ebml_vint(buf: bytes, i: int) -> tuple[int, int, bool] | None:
    """Parse an EBML variable-size integer at *buf[i]*.

    Returns ``(value, bytes_consumed, is_unknown)`` or None when the VINT is
    malformed (bad leading byte) or truncated.  The first ``n`` leading zero
    bits give the byte length; the value includes the marker bit (so a length
    VINT's value is its length + marker).  ``is_unknown`` is True when the
    data bits of the first byte are ALL 1 (a length VINT then means
    "unknown length").  A value of 0 with ``is_unknown`` False is the legal
    zero-length encoding (an empty element).
    """
    if i < 0 or i >= len(buf):
        return None
    lead = buf[i]
    if lead == 0:
        return None
    n = 1
    while n <= 8 and not (lead & (0x80 >> (n - 1))):
        n += 1
    if n > 8:
        return None  # invalid: 8+ leading zero bits
    if i + n > len(buf):
        return None  # truncated VINT
    value = lead & (0xFF >> n)  # strip the marker bit
    for j in range(1, n):
        value = (value << 8) | buf[i + j]
    # All-1 DATA bits means "unknown length": for an n-byte VINT that is
    # (1 << (7*n)) - 1 (n=1 → 127 == 0xFF).  Comparing against (1<<n)-1
    # wrongly flags 0x81 (length 1) as unknown and misses 0xFF.
    is_unknown = value == (1 << (7 * n)) - 1
    return value, n, is_unknown


def _parse_ebml_doctype(head: bytes) -> str:
    """Parse the real EBML ``DocType`` element within the bounded window.

    Byte layout of every real EBML file: the 4-byte signature ``1A 45 DF A3``,
    then the ROOT element's size VINT at offset 4, then the root element's
    CHILDREN (EBMLVersion, DocType, ...).  The root size VINT must therefore be
    parsed FIRST — its data bytes are not an element ID.  Children are walked
    within ``[body_start, min(len(head), 4096, body_start + root_size)]``.
    An unknown-length root (all-1 data bits) is scanned across the whole 4 KiB
    window instead.  Returns the lowercased DocType string (``"webm"`` /
    ``"matroska"`` / ``""`` for an unrecognised container), or ``None`` when
    the element stream is malformed / truncated inside the window — the caller
    then falls back to mkv instead of guessing.

    A finite root declaring more bytes than the reader actually supplied is
    NOT malformed: children are still scanned in ``[body_start, end]`` (the
    intersection of the declared body and the bounded window).  There is no
    "rewind to offset 4 and treat the size VINT as an element ID" fallback —
    that only manufactured false DocTypes from a legal size byte.
    """
    end = min(len(head), _EBML_DOCTYPE_WINDOW)
    body_start = 4
    size_res = _parse_ebml_vint(head, 4)
    if size_res is not None:
        root_size, root_size_n, root_unknown = size_res
        body_start = 4 + root_size_n
        if not root_unknown:
            # A root whose declared length exceeds the window is still
            # scanned up to the window end; just clamp the upper bound.
            body_end = body_start + root_size
            if body_end < end:
                end = body_end
    # No parsable root size VINT at all (truncated/absent): the window starts
    # directly with children from offset 4.
    i = body_start
    while i < end:
        id_res = _parse_ebml_vint(head, i)
        if id_res is None:
            return None
        _elem_id, id_n, _id_unknown = id_res
        # Compare the RAW wire bytes of the element ID (marker bit included).
        if head[i:i + id_n] == _EBML_DOC_TYPE_ID_BYTES:
            size_res = _parse_ebml_vint(head, i + id_n)
            if size_res is None:
                return None
            data_size, size_n, data_unknown = size_res
            if data_unknown:
                return None  # unknown length: cannot be trusted
            content_start = i + id_n + size_n
            content_end = content_start + data_size
            if content_end > end:
                return None  # extends past the bounded window
            try:
                return head[content_start:content_end].decode("ascii").strip().lower()
            except UnicodeDecodeError:
                return ""
        size_res = _parse_ebml_vint(head, i + id_n)
        if size_res is None:
            return None
        data_size, size_n, data_unknown = size_res
        # A skipped child with an unknown length cannot be stepped over — its
        # data has no bounded extent, so stop scanning instead of guessing.
        if data_unknown:
            return None
        # Otherwise the value is the literal byte length (0 = empty element).
        content_start = i + id_n + size_n
        content_end = content_start + data_size
        if content_end > end:
            # Element extends past the bounded window: malformed/oversized header.
            return None
        i = content_end
    return ""


def detect_video_container_from_head(head: bytes) -> tuple[str, str]:
    """Detect video container (ext, mime) from the head magic bytes.

    ISO ``ftyp`` brand box: ``qt  `` major brand → ``mov``/quicktime,
    otherwise ``mp4``. EBML signature ``\x1a\x45\xdf\xa3``: the REAL
    ``DocType`` element is parsed inside a bounded 4 KiB window (no naked
    substring search): ``webm`` → webm, ``matroska`` → mkv, anything else
    (or a malformed/truncated element stream) → mkv.  ``OggS`` is an
    explicitly unsupported container and raises ValueError — never handed
    to the model as MP4.
    Raises ValueError for an empty head or an Ogg container.
    """
    if not head:
        raise ValueError("视频内容为空，解密失败")
    if head.startswith(b"OggS"):
        raise ValueError("unsupported video container: ogg")
    if head[:4] == b"\x1a\x45\xdf\xa3":
        doctype = _parse_ebml_doctype(head)
        if doctype == "webm":
            return ("webm", "video/webm")
        return ("mkv", "video/x-matroska")
    if head[4:8] == b"ftyp":
        if head[8:12] == b"qt  ":
            return ("mov", "video/quicktime")
        return ("mp4", "video/mp4")
    return ("mp4", "video/mp4")


def detect_video_ext_from_head(head: bytes) -> str:
    """Back-compat alias returning only the container extension."""
    return detect_video_container_from_head(head)[0]


def video_cipher_limit(plain_limit: int) -> int:
    """Cipher-byte cap for a plaintext cap (PKCS#7 slack: one 16-byte block).

    Single source shared with ``ilink.download_and_decrypt_media_to_path``:
    a valid plaintext of ``plain_limit`` bytes occupies up to
    ``16 * (plain_limit // 16 + 1)`` ciphertext bytes.
    """
    plain = max(int(plain_limit), 1)
    return 16 * (plain // 16 + 1)


def _check_video_declared_size(video_size) -> None:
    """Fast-reject an inbound ``video_size`` that already exceeds the video cap.

    ``video_size`` is the *ciphertext* byte count, which is PKCS#7 padded, so
    the cap is ``cipher_limit`` — identical to the download-time cap in
    ``ilink.download_and_decrypt_media_to_path`` (no extra slack beyond the
    one cipher block built into ``video_cipher_limit``).
    """
    if video_size is None:
        return
    try:
        size = int(video_size)
    except (TypeError, ValueError):
        return
    plain_limit = max(int(config.max_inbound_video_bytes), 1)
    cipher_limit = video_cipher_limit(plain_limit)
    if size > cipher_limit:
        raise ValueError(
            f"入站视频过大（{size} > {cipher_limit} 字节，未开始下载）"
        )


# Fixed bridge-generated video filename prefix: cleanup only ever deletes
# videos/ entries whose names start with this prefix (see cleanup.py).
VIDEO_FILE_PREFIX = "vid_"

# POSIX-only directory flags.  On platforms without O_DIRECTORY / O_NOFOLLOW
# (native Windows, per the platform-support matrix) these degrade to plain
# O_RDONLY and the dir_fd kwargs are omitted by the helpers below.
_HAS_O_DIRECTORY = hasattr(os, "O_DIRECTORY")
_HAS_O_NOFOLLOW = hasattr(os, "O_NOFOLLOW")


def _replace_kwargs(videos_fd: int) -> dict:
    """os.replace kwargs anchoring the atomic commit on the held videos fd.

    POSIX: ``src_dir_fd`` / ``dst_dir_fd`` both pinned to *videos_fd*.
    Windows / no-dir_fd platforms: ``src``/``dst`` are PASSED IN as verified
    full paths (``os.path.join(videos_dir, name)``) so os.replace never sees a
    bare relative name resolved against the process CWD.
    """
    if _HAS_O_DIRECTORY:
        return {"src_dir_fd": videos_fd, "dst_dir_fd": videos_fd}
    return {}


def _dir_flags() -> int:
    """O_RDONLY flags for opening a directory: adds O_DIRECTORY|O_NOFOLLOW when
    the platform defines them (POSIX), plain O_RDONLY otherwise (Windows)."""
    flags = os.O_RDONLY
    if _HAS_O_DIRECTORY:
        flags |= os.O_DIRECTORY
    if _HAS_O_NOFOLLOW:
        flags |= os.O_NOFOLLOW
    return flags


def _open_dir(path: str, dir_fd=None) -> int:
    """Open a directory anchored on *dir_fd* when the platform supports it.

    POSIX: ``O_RDONLY | O_DIRECTORY | O_NOFOLLOW`` (a symlinked dir is refused).
    Windows / no-dir_fd platforms: NOT called for directories at all — the
    Windows branch of :func:`download_and_save_video` validates each directory
    with :func:`_is_symlink_or_reparse` then uses full joined paths.
    """
    flags = _dir_flags()
    if dir_fd is not None and _HAS_O_DIRECTORY:
        return os.open(path, flags, dir_fd=dir_fd)
    return os.open(path, flags)


def _is_symlink_or_reparse(path: str) -> bool:
    """True when *path* is a symlink or a Windows junction/reparse point.

    POSIX: ``os.path.islink``.  Windows: also reject any directory carrying
    ``FILE_ATTRIBUTE_REPARSE_POINT`` (covers junctions that ``islink`` alone
    misses).  Missing paths are NOT symlinks — the caller decides whether to
    create them.
    """
    if os.path.islink(path):
        return True
    if os.name == "nt" and hasattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT"):
        try:
            st = os.lstat(path)
            return bool(getattr(st, "st_file_attributes", 0) &
                        stat.FILE_ATTRIBUTE_REPARSE_POINT)
        except OSError:
            return False
    return False


def _video_entry_identity(videos_fd: int, videos_dir: str, name: str,
                          use_fd: bool) -> tuple[int, int] | None:
    """Non-following ``(st_dev, st_ino)`` of the ``videos/<name>`` entry.

    POSIX: relative *name* + ``dir_fd=videos_fd`` (a swapped intermediate
    directory cannot retarget the stat).  Windows / no-dir_fd: the full joined
    path, refused outright when ``videos_dir`` became a symlink/reparse point.
    Returns None when the entry is absent or cannot be stat'ed — the caller
    must then treat the identity as UNKNOWN and never delete anything.
    """
    try:
        if use_fd:
            st = os.stat(name, dir_fd=videos_fd, follow_symlinks=False)
        else:
            if _is_symlink_or_reparse(videos_dir):
                return None
            st = os.stat(os.path.join(videos_dir, name), follow_symlinks=False)
    except OSError:
        return None
    if os.name == "nt" and (st.st_ino == 0 or st.st_dev == 0):
        # Windows: (st_dev, st_ino) does NOT uniquely identify a file there —
        # [MS-FSCC] 2.4.20 says a volume without file reference numbers MUST
        # report st_ino == 0, and CPython's st_dev may be 0 too.  A zero
        # identity therefore matches EVERY file on such a volume, so it is
        # reported as UNKNOWN (None): the caller must never delete by name or
        # deliver on it (the same fail-safe contract as a missing entry).
        return None
    return (st.st_dev, st.st_ino)


def _dir_identity_matches(path: str, expect: tuple[int, int] | None) -> bool:
    """True when *path* still resolves to the directory inode in *expect*.

    Used on the no-dir_fd path, where every delete/stat resolves through
    ``videos_dir`` itself: a retargeted parent would otherwise redirect the
    operation onto another tree.  An unknown identity (*expect* is None) never
    matches.
    """
    if expect is None:
        return False
    if _is_symlink_or_reparse(path):
        return False
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return False
    if os.name == "nt" and (st.st_ino == 0 or st.st_dev == 0):
        # Zero identity on Windows = "no usable file ID on this volume"
        # ([MS-FSCC] 2.4.20): it matches every file, so it never matches.
        return False
    return (st.st_dev, st.st_ino) == expect


def _unlink_video_temp(tmp_name: str, videos_fd: int, videos_dir: str,
                       use_fd: bool = True,
                       expect_id: tuple[int, int] | None = None,
                       expect_parent_id: tuple[int, int] | None = None) -> bool:
    """Failure cleanup: unlink a videos/ entry anchored on the held videos fd.

    POSIX: relative name + ``dir_fd=videos_fd`` — a swapped intermediate
    directory can never retarget the delete.  Windows / no-dir_fd: the VERIFIED
    full path ``os.path.join(videos_dir, tmp_name)`` (never the bare relative
    name, which would resolve against the process CWD).

    Deletion requires a KNOWN identity: when *expect_id* (``(st_dev, st_ino)``)
    is None the entry is left in place, because without a recorded inode there
    is no way to tell our file from a foreign one swapped into the same name
    (fail safe — never a blind delete by name).  With an identity, the entry is
    FIRST re-checked with a non-following stat and only unlinked when it still
    points at that exact inode — an externally swapped entry (e.g. a symlink
    to an out-of-session canary) is never unlinked by name.  *expect_parent_id*
    does the same for the videos/ DIRECTORY on the no-dir_fd path.  Any OSError
    is swallowed (best-effort cleanup).  Returns True when the entry was
    removed.
    """
    if expect_id is None:
        return False  # identity unknown: never delete by name
    if not use_fd and expect_parent_id is not None:
        if not _dir_identity_matches(videos_dir, expect_parent_id):
            return False  # parent dir swapped: never delete through it
    if _video_entry_identity(videos_fd, videos_dir, tmp_name, use_fd) != expect_id:
        return False  # not our inode (or unknown): leave the foreign entry alone
    target = tmp_name if use_fd else os.path.join(videos_dir, tmp_name)
    try:
        os.unlink(target, dir_fd=videos_fd if use_fd else None)
        return True
    except OSError:
        return False


async def _join_close_task(task) -> tuple[bool, BaseException | None]:
    """Join a close/hash worker task UNTIL it truly returns (same loop as
    ``ilink._join_task``).

    ``shield`` alone detaches the awaiting coroutine on cancellation while the
    close thread keeps running; loop until the task is done and report

    * whether a cancellation was absorbed by this join (the caller re-raises it
      AFTER cleanup), and
    * the worker's OWN exception (``None`` when it closed cleanly) — the success
      path MUST inspect it: a write error surfaced only by ``close()`` means the
      bytes on disk are not the bytes sniffed, so committing is forbidden.
    """
    if task is None:
        return False, None
    absorbed = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            absorbed = True
        except BaseException:
            break
    close_err: BaseException | None = None
    try:
        task.result()
    except BaseException as exc:  # noqa: BLE001 - reported to the caller
        close_err = exc
    return absorbed, close_err


async def download_and_save_video(
    client: ILinkClient,
    session_dir: str,
    media: dict,
    video_size=None,
):
    """Stream-download + decrypt an inbound video to ``videos/vid_<hex12>.<ext>``.

    Uses ``config.max_inbound_video_bytes`` / ``config.inbound_video_download_timeout``.
    Memory is O(1): ciphertext never fully resides in RAM — the streaming
    decryptor in :meth:`ILinkClient.download_and_decrypt_media_to_path` writes
    the plaintext into the ALREADY-OPEN temp file object passed in below.
    End-to-end anchoring: the session dir and the ``videos`` dir are opened
    once with ``O_DIRECTORY | O_NOFOLLOW`` and the ``videos_fd`` is held for
    the WHOLE download/sniff/commit/cleanup lifecycle; the unique temp file is
    created once with ``O_CREAT | O_EXCL | O_RDWR | O_NOFOLLOW`` mode 0600 and
    its fd is handed straight to the decryptor (no second path-based open, no
    ``.part.part``, never truncating a symlink target).  The container
    extension is sniffed from the SAME open file object: after the decryptor
    returns, ``flush()`` then ``seek(0)`` on that handle and read the head
    window — the bytes committed are provably the bytes sniffed (no name-based
    re-open that could be swapped in between).  A sniff failure / empty
    plaintext / OggS payload aborts and unlinks the temp relative to the held
    fd ONLY; success atomically renames within the same fd, preserving 0600.
    A single ``finally`` closes the handle and, iff this call CREATED the temp
    and did not COMMIT it, reclaims it — so no plaintext ``.part`` survives an
    Ogg rejection, empty download, sniff error or failed rename.  The temp
    inode's identity is recorded at EXCLUSIVE-CREATE time, so every failure
    branch (including an early download error / cancellation) reclaims by
    identity instead of by name, and the post-commit rollback is identity-
    guarded too.  On the success path the joined ``close()`` task's own error is
    re-raised into that cleanup: a write error surfaced only at close time is
    NEVER committed and reported as a valid video.
    Descriptor ownership is explicit: the bare FD returned by ``os.open`` stays
    owned by this function until ``os.fdopen`` takes it over (``fstat`` /
    registry / ``fdopen`` failures close it in ``finally`` — never leaked), and
    on POSIX a ``dup`` of the WRITTEN inode is taken IMMEDIATELY after the
    exclusive create and held until the post-commit verification and the
    rollback have both finished, so the recorded ``(st_dev, st_ino)`` can never
    be a recycled inode number and every identity comparison is sound.  When
    that ``dup`` itself fails there is no anchor at all: nothing is then deleted
    by name (the entry is left to the TTL sweeper).  Cleanup deletes an entry only when its identity is
    confirmed immediately before the unlink; an unknown or mismatching identity
    leaves the (foreign) entry in place.
    On platforms without ``dir_fd`` (native Windows) every operation uses the
    VERIFIED full path ``os.path.join(videos_dir, name)`` (symlink/reparse-point
    refused), never a bare relative name resolved against the process CWD.
    Windows trust boundary: ``(st_dev, st_ino)`` does NOT uniquely identify a
    file there ([MS-FSCC] 2.4.20: a volume without file reference numbers MUST
    report ``st_ino == 0``, and ``st_dev`` may be 0 too), so a ZERO identity is
    treated as UNKNOWN — the commit is refused and nothing is deleted by name
    (fail safe, identical to a missing identity).  After a Windows commit the
    delivered file is additionally re-verified by CONTENT (size + chunked
    SHA-256 against the decryptor's own hash), because no handle pins the inode
    through that window.
    Returns ``(save_path, nbytes, ext, sha256, item)``.
    """
    _check_video_declared_size(video_size)
    max_bytes = max(int(config.max_inbound_video_bytes), 1)
    timeout = float(config.inbound_video_download_timeout)
    videos_dir = os.path.join(session_dir, "videos")
    # POSIX fd-anchored path is used ONLY on non-Windows platforms that have
    # both O_DIRECTORY and dir_fd support.  Windows (os.name == "nt") and any
    # no-dir_fd platform NEVER open a DIRECTORY with os.open: junction/reparse
    # points can be opened as normal dirs there, so each directory is instead
    # validated with _is_symlink_or_reparse and full joined paths are used.
    use_fd = (
        os.name != "nt" and _HAS_O_DIRECTORY and _HAS_O_NOFOLLOW
        and os.open in getattr(os, "supports_dir_fd", ())
    )
    sess_fd: int | None = None
    videos_fd: int | None = None
    file_obj = None
    # Bare descriptor returned by os.open: OWNED by raw_fd until os.fdopen
    # hands it to *file_obj* (then it is cleared).  Any exception in between
    # (fstat / registry / fdopen) is closed by the finally — never leaked.
    raw_fd: int | None = None
    # POSIX only: a second reference to the WRITTEN inode, dup'ed IMMEDIATELY
    # after the exclusive create and held until the post-commit verification
    # and the rollback are both finished (see the dup below).  While it is open
    # the recorded (st_dev, st_ino) cannot be a recycled inode number, which is
    # what makes every identity-guarded delete sound.  If the dup itself fails
    # there is NO anchor and nothing may be deleted by name.
    hold_fd: int | None = None
    tmp_name = ""
    save_name = ""
    created_part = False
    # Commit lifecycle states (M1/M9): "created" (temp inode only) →
    # "renamed" (os.replace committed) → "verified" (final delivery path
    # identity confirmed); "swapped" (pre-commit stat showed the directory
    # entry no longer points at our inode — NEVER unlink by name).
    state = "created"
    written_stat = None  # (st_dev, st_ino) of the inode we actually wrote
    videos_stat = None  # (st_dev, st_ino) of the videos/ dir inode we opened
    absorbed_cancel = False  # cancellation absorbed while joining close()
    try:
        if use_fd:
            # Relative chain anchored on the verified session dir: a
            # swapped intermediate directory cannot retarget the opens.
            sess_fd = _open_dir(session_dir)
            _videos_open_name = "videos"
        else:
            # Windows / no-dir_fd: validate each directory level WITHOUT
            # opening it.  A junction at session_dir or videos/ is rejected.
            if _is_symlink_or_reparse(session_dir):
                raise ValueError("会话目录不可用（符号链接或目录联接），拒绝写入视频")
            if _is_symlink_or_reparse(videos_dir):
                raise ValueError("videos 目录不可用（符号链接或目录联接），拒绝写入视频")
        if use_fd:
            try:
                videos_fd = _open_dir("videos", dir_fd=sess_fd)
            except FileNotFoundError:
                os.mkdir("videos", mode=0o700, dir_fd=sess_fd)
                videos_fd = _open_dir("videos", dir_fd=sess_fd)
            except NotADirectoryError:
                # A symlink/non-dir at videos/: O_NOFOLLOW refused it.
                raise ValueError("videos 目录不可用（符号链接或缺失），拒绝写入视频") from None
            _vst0 = os.fstat(videos_fd)
            videos_stat = (_vst0.st_dev, _vst0.st_ino)
        else:
            if not os.path.isdir(videos_dir):
                os.mkdir(videos_dir, mode=0o700)
            if _is_symlink_or_reparse(videos_dir):
                raise ValueError("videos 目录不可用（符号链接或目录联接），拒绝写入视频")
            videos_fd = -1  # sentinel: no fd; all ops use full joined paths
            _vst0 = os.stat(videos_dir, follow_symlinks=False)
            videos_stat = (_vst0.st_dev, _vst0.st_ino)
        tmp_name = f"{VIDEO_FILE_PREFIX}{uuid.uuid4().hex[:12]}.part"
        # Exclusive 0600 temp file — the ONLY inode carrying plaintext for the
        # whole download.  O_EXCL means a raced-in symlink can never be
        # followed or truncated; the fd is handed directly to the decryptor.
        _creat_flags = os.O_RDWR | os.O_CREAT | os.O_EXCL
        if use_fd and _HAS_O_NOFOLLOW:
            _creat_flags |= os.O_NOFOLLOW
        # POSIX and Windows BOTH register the FULL path under videos/ so the
        # registry key matches cleanup.py's _is_active_part(os.path.join(root,
        # name)) lookup exactly — a bare relative leaf name would abspath to
        # the process CWD and the TTL protection would be empty.
        _tmp_target = os.path.join(videos_dir, tmp_name)
        raw_fd = os.open(
            tmp_name if use_fd else _tmp_target,
            _creat_flags,
            0o600,
            dir_fd=videos_fd if use_fd else None,
        )
        created_part = True
        try:
            # M1 identity recorded IMMEDIATELY on exclusive create (not after
            # the download/sniff): an early download failure or cancellation
            # must already be able to reclaim the .part by IDENTITY, never by
            # name (a foreign entry swapped into that name must survive).
            _wst0 = os.fstat(raw_fd)
            if os.name == "nt" and (_wst0.st_ino == 0 or _wst0.st_dev == 0):
                # R10 (Windows trust boundary): on a volume without file
                # reference numbers Windows reports st_ino == 0 ([MS-FSCC]
                # 2.4.20), so (st_dev, st_ino) would match EVERY file there
                # and the identity guard would be worthless — an external file
                # swapped into the temp name could be committed and delivered
                # as the decrypted video, or deleted by name on rollback.
                # Record the identity as UNKNOWN instead: that lands straight
                # in the existing fail-safe contract — the pre-commit check
                # refuses to commit (never deliver a foreign file) and the
                # finally deletes NOTHING by name (the entry is left to the
                # TTL sweeper).
                written_stat = None
            else:
                written_stat = (_wst0.st_dev, _wst0.st_ino)
            _register_active_part(_tmp_target)
            # M1/R9: pin the WRITTEN inode HERE — right after the exclusive
            # create and BEFORE os.fdopen — so the recorded identity is anchored
            # on EVERY failure path (fdopen, download, empty download,
            # cancellation, sniff, close() and os.replace failures), not just
            # the post-sniff window.  Once the only handle is closed the kernel
            # may reclaim the inode and hand its NUMBER to a DIFFERENT file, so
            # a later (st_dev, st_ino) == written_stat check could match two
            # generations of file and the identity-guarded rollback would delete
            # a FOREIGN entry.  Windows never dups: the open handle already
            # prevents an external unlink there, and an extra handle would block
            # our own os.replace / os.unlink.
            if os.name != "nt":
                hold_fd = os.dup(raw_fd)
            # The decryptor receives the open FILE OBJECT (never closed by it):
            # writes go straight into this exclusive temp inode.
            file_obj = os.fdopen(raw_fd, "r+b")
        except BaseException:
            # Ownership stays with raw_fd: the finally closes the bare FD.
            raise
        raw_fd = None  # os.fdopen owns the descriptor now
        sha256, nbytes = await client.download_and_decrypt_media_to_path(
            media, file_obj, max_bytes=max_bytes, timeout=timeout,
        )
        if nbytes == 0:
            raise ValueError("视频内容为空")
        # Sniff on the SAME open handle: flush the buffered writes, rewind and
        # read the head window from offset 0.  No name-based re-open — the
        # bytes sniffed are provably the bytes committed.  Any failure (empty
        # head, malformed stream, OggS) aborts — no .mp4 fallback.
        file_obj.flush()
        file_obj.seek(0)
        head = file_obj.read(_EBML_DOCTYPE_WINDOW)
        ext, mime = detect_video_container_from_head(head)
        # M1 identity was captured on exclusive create (above), from the very
        # inode the decryptor wrote through this handle: the pre-commit stat
        # below compares the directory ENTRY against it, so a swapped entry can
        # never be committed/delivered as if it were our plaintext.
        save_name = f"{VIDEO_FILE_PREFIX}{uuid.uuid4().hex[:12]}.{ext}"
        # M3/M4 file-object mode: close the handle in a TRACKABLE worker task
        # and JOIN it with the same shield loop as ilink._join_task until the
        # close thread truly returns — a bare shield would detach on
        # cancellation and let unlink/commit race the still-open fd.  Any
        # cancellation absorbed while joining is recorded and re-raised AFTER
        # the .part cleanup in finally.
        _fo = file_obj
        file_obj = None
        _close_task = asyncio.ensure_future(asyncio.to_thread(_fo.close))
        _absorbed, _close_err = await _join_close_task(_close_task)
        if _absorbed:
            absorbed_cancel = True
        # A write error reported ONLY by close() means the plaintext on disk is
        # not provably the bytes sniffed/hashed: re-raise it into the failure
        # cleanup (finally reclaims the .part) — NEVER rename and report success.
        if _close_err is not None:
            raise _close_err
        # A cancel absorbed during the close join means the caller wanted OUT:
        # stop before the commit (finally reclaims the .part, then the
        # CancelledError is re-raised).
        if absorbed_cancel:
            raise asyncio.CancelledError()
        # M1/M9 pre-commit identity: AFTER the close thread fully returned and
        # IMMEDIATELY before os.replace, re-check that the temp name still
        # points at the inode we wrote (non-following stat; on Windows re-check
        # the parent dir is not a reparse point first).  If the entry was
        # swapped by someone else, mark state="swapped" and fail — the finally
        # must NEVER unlink the foreign entry by name.
        if use_fd:
            _pst = os.stat(tmp_name, dir_fd=videos_fd, follow_symlinks=False)
        else:
            if _is_symlink_or_reparse(videos_dir):
                state = "swapped"
                raise ValueError("视频临时文件已被替换，拒绝提交")
            _pst = os.stat(os.path.join(videos_dir, tmp_name),
                           follow_symlinks=False)
        if (_pst.st_dev, _pst.st_ino) != written_stat:
            state = "swapped"
            raise ValueError("视频临时文件已被替换，拒绝提交")
        if use_fd:
            os.replace(tmp_name, save_name, **_replace_kwargs(videos_fd))
        else:
            os.replace(
                os.path.join(videos_dir, tmp_name),
                os.path.join(videos_dir, save_name),
            )
        # Committed: the temp name is gone; the final name now carries our
        # inode.  Rollback of a failed post-commit check unlinks the FINAL
        # name (identity-guarded), never the (already moved) temp name.
        state = "renamed"
        # M1/M9 post-commit identity: verify the ACTUAL delivery path handed
        # to the model — final_path itself AND its videos/ parent — instead of
        # only the held videos_fd, so a renamed/redirected videos dir can never
        # make us return a path pointing at another file.  Only a passing check
        # advances to "verified"; a failure raises and the finally rolls back.
        final_path = os.path.join(videos_dir, save_name)
        if _is_symlink_or_reparse(videos_dir):
            raise ValueError("视频提交后身份校验失败")
        try:
            _fst = os.stat(final_path, follow_symlinks=False)
        except OSError:
            # Delivered path does not exist (videos/ swapped away between
            # replace and stat): verification failed — roll back.
            raise ValueError("视频提交后身份校验失败") from None
        # The videos/ PARENT of the delivered path must still be the same
        # directory inode the session-dir chain verified at open time: a
        # videos/ dir swapped or re-targeted between open and delivery must
        # not be trusted as the delivery location.
        _vst = os.stat(videos_dir, follow_symlinks=False)
        if (_fst.st_dev, _fst.st_ino) != written_stat:
            raise ValueError("视频提交后身份校验失败")
        if (_vst.st_dev, _vst.st_ino) != videos_stat:
            raise ValueError("视频提交后身份校验失败")
        if os.name == "nt":
            # R10 (Windows trust boundary): Windows gets NO inode anchor here
            # (no dir_fd, and a second handle would block our own
            # os.replace/os.unlink), so the identity checks above are
            # name+inode based only and the window between the joined close()
            # and os.replace is not pinned by any open handle.  Add a cheap
            # CONTENT check of the file actually handed to the model: its size
            # and its chunked SHA-256 must equal what the streaming decryptor
            # wrote.  An external file swapped in during that window is thus
            # never delivered.  POSIX needs none of this: hold_fd + dir_fd pin
            # the inode end to end (behaviour unchanged there).
            #
            # R11: the size is compared FIRST, so a file that grew (or was
            # replaced by a bigger one) is refused without reading it, and
            # the hash read below is bounded to ``nbytes + 1`` — never to EOF.
            if _fst.st_size != nbytes:
                state = "swapped"
                raise ValueError("视频提交后身份校验失败")
            # The hash runs in its OWN worker task and is joined with the same
            # shield loop as close(): a batch cancellation must wait for that
            # thread to close its read handle BEFORE the finally rolls the
            # final name back (never unlink under an open reader) and the
            # CancelledError is re-raised.
            _hash_task = asyncio.ensure_future(
                asyncio.to_thread(
                    _sha256_file_chunked, final_path, max_bytes=nbytes + 1
                )
            )
            _hash_absorbed, _hash_err = await _join_close_task(_hash_task)
            if _hash_absorbed:
                absorbed_cancel = True
            if _hash_err is not None:
                # A hash failure (e.g. the delivered path vanished between
                # stat and open) is an identity-verification failure: refuse
                # delivery and leave the suspicious entry alone.
                state = "swapped"
                raise ValueError("视频提交后身份校验失败") from None
            if absorbed_cancel:
                # The caller wanted OUT while the reader was running: the
                # join above already waited for it to close the handle, so
                # the finally may roll back and then propagate.
                raise asyncio.CancelledError()
            _delivered_sha, _delivered_len = _hash_task.result()
            if _delivered_len != nbytes or _delivered_sha != sha256:
                # Content mismatch: mark the entry SWAPPED (the finally then
                # deletes NOTHING — a foreign file must never be unlinked by
                # name) and refuse the delivery.
                state = "swapped"
                raise ValueError("视频提交后身份校验失败")
        state = "verified"
    finally:
        # One unified cleanup driven by the commit lifecycle state:
        # - close a still-open handle first (trackable task, joined to its
        #   thread — never a detached shield);
        # - close a bare os.open descriptor that os.fdopen never took over;
        # - unregister the FULL-path registry key;
        # - "created": reclaim OUR temp inode (identity-guarded; a swapped
        #   entry is left alone);
        # - "renamed": post-commit verification failed — roll back the FINAL
        #   name under videos/ (identity-guarded on BOTH the entry and, on the
        #   no-dir_fd path, the parent dir);
        # - "swapped" / "verified": never delete anything.
        # An UNKNOWN identity (written_stat is None) deletes NOTHING: without a
        # recorded inode a name-based unlink could hit a foreign entry.
        if file_obj is not None:
            _fo = file_obj
            file_obj = None
            _close_task = asyncio.ensure_future(asyncio.to_thread(_fo.close))
            _absorbed, _ = await _join_close_task(_close_task)
            if _absorbed:
                absorbed_cancel = True
        if raw_fd is not None:
            # os.open succeeded but os.fdopen never took ownership (fstat,
            # registry, dup or fdopen raised): close the bare FD here so it can
            # never leak, before any cleanup that might need the name free.
            _fd, raw_fd = raw_fd, None
            try:
                os.close(_fd)
            except OSError:
                pass
        if created_part:
            _unregister_active_part(os.path.join(videos_dir, tmp_name))
        # R9: an identity-based delete is only sound while the recorded inode is
        # still PINNED by an open reference.  On POSIX that reference is
        # hold_fd, dup'ed at exclusive-create time and closed at the very end of
        # this finally: if os.dup itself failed (hold_fd is None) the recorded
        # (st_dev, st_ino) could already belong to a recycled inode number, so
        # NOTHING is deleted by name — the entry is left to the TTL sweeper,
        # exactly like the written_stat is None fail-safe.  Windows never dups
        # (see the create path), so there the guard stays on written_stat —
        # which is None whenever Windows reports a zero (unusable) file ID.
        _anchor_ok = written_stat is not None and (
            os.name == "nt" or hold_fd is not None
        )
        if created_part and state == "created" and _anchor_ok:
            _unlink_video_temp(
                tmp_name, videos_fd if use_fd else -1, videos_dir,
                use_fd=use_fd, expect_id=written_stat,
                expect_parent_id=videos_stat,
            )
        elif (created_part and state == "renamed" and save_name
              and _anchor_ok):
            # Roll back the FINAL name anchored on videos/: unlink removes the
            # directory entry only — a symlink swapped into that name is never
            # followed, its (canary) target is untouched.  The identity is
            # re-confirmed HERE, immediately before the destructive unlink (and
            # _unlink_video_temp re-checks it again): an entry replaced in
            # between — or a videos/ dir that is no longer the inode we opened —
            # is left in place, never deleted by name.  hold_fd keeps our own
            # inode alive, so a matching (st_dev, st_ino) cannot be a reused
            # inode number belonging to a different generation of file.
            _entry_ok = use_fd or _dir_identity_matches(videos_dir, videos_stat)
            if _entry_ok:
                _entry_ok = _video_entry_identity(
                    videos_fd if use_fd else -1, videos_dir, save_name, use_fd
                ) == written_stat
            if _entry_ok:
                _unlink_video_temp(
                    save_name, videos_fd if use_fd else -1, videos_dir,
                    use_fd=use_fd, expect_id=written_stat,
                    expect_parent_id=videos_stat,
                )
        if videos_fd is not None and videos_fd >= 0:
            try:
                os.close(videos_fd)
            except OSError:
                pass
        if sess_fd is not None:
            try:
                os.close(sess_fd)
            except OSError:
                pass
        if hold_fd is not None:
            # LAST: the inode reference must outlive the whole post-commit
            # verification / rollback window above (it was taken at exclusive
            # create, so it also pins every early-failure rollback), and never
            # leaks.
            _hfd, hold_fd = hold_fd, None
            try:
                os.close(_hfd)
            except OSError:
                pass
        # Re-raise absorbed cancellation ONLY after close/unlink are done.
        if absorbed_cancel:
            raise asyncio.CancelledError()
    save_path = final_path
    item = MediaItem(
        kind="video",
        local_path=save_path,
        mime=mime,
        sha256=sha256,
        size=nbytes,
        original_name="",
    )
    return save_path, nbytes, ext, sha256, item


def resolve_authorized_add_dirs() -> list[str]:
    """Collect currently-validated ``add_dirs`` roots (single source)."""
    # Single source of truth: the add-dir cap is MAX_ADD_DIRS (16) everywhere;
    # a lower ad-hoc cap here would mark authorized 11th..16th @path as blocked.
    try:
        stored = (load_prefs().get("add_dirs") or [])[:MAX_ADD_DIRS]
    except Exception:
        stored = []
    roots: list[str] = []
    for d in stored:
        ok, resolved = validate_add_dir(d)
        if ok and resolved:
            roots.append(resolved)
    return roots


async def download_and_save_media(
    client: ILinkClient,
    session_dir: str,
    kind: str,
    media: dict,
    file_name: str = "",
    sem: asyncio.Semaphore | None = None,
    video_size=None,
):
    """Download+decrypt one media item, write once (worker thread), hash once.

    ``kind == "video"`` delegates to :func:`download_and_save_video` (streaming
    O(1)-memory decrypt to ``videos/vid_<hex12>.<ext>``) INSIDE the shared
    semaphore critical section, so batch video downloads share the same bounded
    concurrency as images/files (never an early return bypassing ``sem``).
    Image/file keep the buffered write path.

    Returns ``(save_path, nbytes, ext, item)`` for ``image``/``file``; a
    ``video`` returns the 5-tuple ``(save_path, nbytes, ext, sha256, item)``.
    The image/file sha256 is computed in the same worker thread as the write,
    so there is zero second disk read and no event-loop blocking.  The decrypted
    buffer is released in ``finally``.
    """
    async def _do():
        if kind == "video":
            return await download_and_save_video(client, session_dir, media, video_size)

        plain_bytes = await client.download_and_decrypt_media(media)
        try:
            if kind == "image":
                ext = detect_image_ext(plain_bytes)
                images_dir = os.path.join(session_dir, "images")
                os.makedirs(images_dir, exist_ok=True)
                try:
                    os.chmod(images_dir, 0o700)
                except OSError:
                    pass
                save_path = os.path.join(images_dir, f"{uuid.uuid4().hex[:12]}.{ext}")
                mime = "image/" + ext
            else:
                files_dir = os.path.join(session_dir, "files")
                os.makedirs(files_dir, exist_ok=True)
                try:
                    os.chmod(files_dir, 0o700)
                except OSError:
                    pass
                ext = os.path.splitext(os.path.basename(file_name or ""))[1]
                save_name = f"{uuid.uuid4().hex[:12]}{ext}" if ext else uuid.uuid4().hex[:12]
                save_path = os.path.join(files_dir, save_name)
                mime = ""
            sha256, nbytes = await asyncio.to_thread(_write_and_hash, save_path, plain_bytes)
            item = MediaItem(
                kind=kind,
                local_path=save_path,
                mime=mime,
                sha256=sha256,
                size=nbytes,
                original_name=file_name or "",
            )
            return save_path, nbytes, ext, item
        finally:
            plain_bytes = None  # release the decrypted buffer ASAP (max 3 resident)

    if sem is None:
        return await _do()
    async with sem:
        return await _do()


async def download_media_batch(
    client: ILinkClient,
    session_dir: str,
    specs: list,
    concurrency: int = _BATCH_MEDIA_DOWNLOAD_CONCURRENCY,
):
    """Download a list of media specs with bounded concurrency.

    Each spec is ``(kind, media, file_name)`` or a 4-tuple
    ``(kind, media, file_name, video_size)`` (``kind == "video"`` uses the
    streaming ``download_and_save_video`` path under the SAME semaphore and
    cancel/gather drain).

    All items — including videos — go through the SAME ``Semaphore(concurrency)``
    critical section (videos never bypass it via an early return).  On
    cancellation every in-flight task is cancelled and awaited
    (``gather(return_exceptions=True)``) before propagating — no dangling HTTP
    streams after ``client.close()`` on relogin.
    """
    sem = asyncio.Semaphore(max(1, int(concurrency)))

    async def _one(spec):
        k, m, fn = spec[0], spec[1], spec[2]
        vsize = spec[3] if len(spec) > 3 else None
        return await download_and_save_media(client, session_dir, k, m, fn, sem, video_size=vsize)

    tasks = [asyncio.create_task(_one(spec)) for spec in specs]
    if not tasks:
        return []
    try:
        return await asyncio.gather(*tasks, return_exceptions=True)
    except BaseException:
        for t in tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


@dataclass
class PreparedTurn:
    """F10 discriminator: ``prompt is None`` means do NOT call gate_and_run."""

    prompt: str | None = None
    error_card: str | None = None
    media_items: list[MediaItem] = field(default_factory=list)
    raw_user_text: str = ""
    errors: list[str] = field(default_factory=list)
    has_multi_media: bool = False
    image_count: int = 0
    file_count: int = 0
    has_text: bool = False


def format_error_card(title: str, detail: str) -> PreparedTurn:
    """Build an error-only PreparedTurn (never executed by the backend)."""
    return PreparedTurn(error_card=format_error(title, detail))


def compose_prompt(
    user_text: str,
    ref_text: str,
    session_dir: str,
    extra_roots: list[str] | None = None,
) -> str:
    """Sanitise the user's own text and prepend the quoted-message block."""
    composed = _sanitize_prompt_at_paths(user_text, session_dir, extra_roots=extra_roots) if user_text else ""
    if ref_text:
        if composed:
            return f"[引用消息]\n{ref_text}\n\n{composed}"
        return f"[引用消息]\n{ref_text}"
    return composed

# Legacy aliases re-exported through main for compatibility.
_detect_image_ext = detect_image_ext


def prepare_media_validation(kind: str, media: dict | None) -> PreparedTurn | None:
    """Validate a single media item's aes_key (F10 discriminator).

    Returns ``None`` when the media is fine and the caller should proceed with
    download/execution; returns a ``PreparedTurn(error_card=..., prompt=None)``
    when the item is unusable, so callers MUST NOT call gate_and_run.

    ``video`` additionally requires ``encrypt_query_param`` or ``full_url``
    (aligned with the official openclaw-weixin client): a missing ``aes_key``
    is a hard reject — never fall back to a plaintext download.
    """
    if media is None:
        # The caller selected this kind but the payload is missing (e.g. the
        # first attachment had no usable media dict): an explicit
        # missing-information error card — never a silent pass-through that
        # would download nothing or hand None to the buffered downloader.
        label = "视频" if kind == "video" else ("图片" if kind == "image" else "文件")
        return format_error_card(f"{label}处理失败", f"{label}信息不完整，请重新发。")
    if kind == "video":
        # Videos: a missing aes_key OR a missing download URL (encrypt_query_param
        # / full_url) is an error card — zero download, no plaintext fallback.
        if not media.get("aes_key"):
            return format_error_card("视频处理失败", "视频信息不完整，请重新发。")
        if not (media.get("encrypt_query_param") or media.get("full_url")):
            return format_error_card("视频处理失败", "视频信息不完整，请重新发。")
        return None
    if not media.get("aes_key"):
        label = "图片" if kind == "image" else "文件"
        return format_error_card(f"{label}处理失败", f"{label}信息不完整，请重新发。")
    return None
