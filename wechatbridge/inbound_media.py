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
import uuid
from dataclasses import dataclass, field

from .formatting import format_error
from .ilink import ILinkClient
from .media import MediaItem
from .result import resolve_facade_attr
from .runner_common import load_prefs, validate_add_dir
from .security import _sanitize_prompt_at_paths
from .workspace import MAX_ADD_DIRS, get_session_dir

logger = logging.getLogger("wechatbridge")

_BATCH_MEDIA_DOWNLOAD_CONCURRENCY = 3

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


def _write_inbound_bytes(save_path: str, data: bytes) -> None:
    """Legacy worker-thread helper (re-exported for compatibility)."""
    with open(save_path, "wb") as f:
        f.write(data)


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
):
    """Download+decrypt one media item, write once (worker thread), hash once.

    Returns ``(save_path, nbytes, ext, sha256)``.  The sha256 is computed in the
    same worker thread as the write, so there is zero second disk read and no
    event-loop blocking.  The decrypted buffer is released in ``finally``.
    """
    async def _do():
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
    specs: list[tuple[str, dict, str]],
    concurrency: int = _BATCH_MEDIA_DOWNLOAD_CONCURRENCY,
):
    """Download a list of ``(kind, media, file_name)`` with bounded concurrency.

    ``>=2`` items use a ``Semaphore(concurrency)`` and a matching number of
    tasks; on cancellation every in-flight task is cancelled and awaited
    (``gather(return_exceptions=True)``) before propagating — no dangling HTTP
    streams after ``client.close()`` on relogin.
    """
    sem = asyncio.Semaphore(max(1, int(concurrency)))
    tasks = [
        asyncio.create_task(download_and_save_media(client, session_dir, k, m, fn, sem))
        for (k, m, fn) in specs
    ]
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
    """
    if media is None:
        return None
    if not media.get("aes_key"):
        label = "图片" if kind == "image" else "文件"
        return format_error_card(f"{label}处理失败", f"{label}信息不完整，请重新发。")
    return None
