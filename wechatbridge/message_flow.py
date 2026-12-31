"""Inbound message-processing pipeline (L5, Commit 4/5).

Holds the single-message and batch body functions extracted from ``main`` so
``main`` stays under the 1100-line budget, with the ref/part extraction helpers.
Cross-cutting dependencies that tests patch on ``wechatbridge.main`` are
resolved *dynamically* at each call site via :func:`_main_attr` (single source
of truth in ``main`` — no module-global shadow copy, no copy-back).  Media
download/write/hash goes through the single ``inbound_media`` pipeline.
The serial-entry invariants and ``_active_run.in_reply_phase`` remain in ``main``.
"""

from __future__ import annotations

import sys
import asyncio
import json
import os
import re
import secrets
import time
import uuid
import logging
from dataclasses import replace as _dc_replace
from io import StringIO

from .ilink import ILinkClient, SendResult, send_succeeded
from .formatting import format_error, format_info, format_notice
from . import inbound_media, tavern_rp
from .prefs import is_rp_api_key_command, redact_rp_api_key_command
from .config import config
from .runner_common import get_session_dir, load_prefs
from .security import _redact_live_key, _sanitize_prompt_at_paths, redact_sensitive_text
from .update_check import maybe_notify_admin
from .outbox import flush_pending_replies, remember_context_token, send_media_to_user, send_to_user
from .outbound_artifacts import send_artifacts_back
from .postrun import current_turn
from .prompting import current_record as _current_record
from .prefs import (
    normalize_prefs, apply_memory_to_active, _default_backend, default_prefs,
)
from .ref_index import lookup_ref_message, record_ref_message, record_ref_messages
from .slash_meta import _HANDLED, _SLASH_FLOW_CTX, _handle_slash
from .result import RunResult


def _extract_extra_texts(result) -> tuple[str, ...]:
    """Extract optional follow-up text bubbles from a RunResult."""
    if isinstance(result, RunResult) and result.extra_texts:
        return tuple(t for t in result.extra_texts if isinstance(t, str) and t)
    return ()


async def _enqueue_outbox_text(text: str) -> None:
    """Append an unsent text bubble to the persistent outbox without sending."""
    if not text:
        return
    from . import outbox as _outbox
    async with _outbox._outbox_lock:
        _outbox._outbox_append({"kind": _outbox._OUTBOX_TEXT, "text": text})


async def _send_bubbles_in_order(
    send_fn,
    send_ok_fn,
    client: ILinkClient,
    first_text: str,
    extra_texts: tuple[str, ...],
    *,
    context_token: str,
    to_user: str,
) -> bool:
    """Send ``[first_text, *extra_texts]`` strictly in order.

    If any bubble fails (already queued into the persistent outbox by
    ``send_to_user``), stop direct sending and enqueue all remaining bubbles
    in order so later replay preserves exact bubble ordering.
    """
    bubbles = [first_text, *extra_texts]
    for idx, bubble in enumerate(bubbles):
        res = await send_fn(
            client,
            bubble,
            context_token=context_token,
            to_user=to_user,
        )
        if not send_ok_fn(res):
            for remaining in bubbles[idx + 1:]:
                if remaining:
                    await _enqueue_outbox_text(remaining)
            return False
    return True
from . import __version__  # noqa: F401

logger = logging.getLogger("wechatbridge")

_REF_TEXT_MAX = 1200
_BATCH_MEDIA_DOWNLOAD_CONCURRENCY = 3
_MULTI_NEWLINE_RE = re.compile(r"\n{2,}")
# Fallback used only when ``wechatbridge.main`` is not imported at all.  While
# main is loaded every read/write goes through sys.modules (never cached), so
# ``mock.patch.object(main, ...)`` is always honoured and no value is copied
# back into main by a leaving call frame.
_pending_confirm_fallback = None


def _get_main_mod():
    """Return the live main module (never cached), importing it if needed."""
    mod = sys.modules.get("wechatbridge.main")
    if mod is None:
        import importlib
        mod = importlib.import_module("wechatbridge.main")
    return mod


def _main_attr(name, default=None):
    """Resolve a possibly-patched symbol from the live ``main`` module."""
    return getattr(_get_main_mod(), name, default)


def _get_pending_confirm():
    """Read the single-source ``pending_confirm`` slot owned by ``main``."""
    return getattr(_get_main_mod(), "pending_confirm", _pending_confirm_fallback)


def _set_pending_confirm(value) -> None:
    """Write ``pending_confirm`` in place — no leaving-frame write-back."""
    global _pending_confirm_fallback
    setattr(_get_main_mod(), "pending_confirm", value)
    _pending_confirm_fallback = value


def _current_rec():
    """The current turn's mutable record (seam 3), if inside process_message."""
    return current_turn.get()


def _source_msg_id(msg: dict) -> str:
    """Upstream message key for MediaItem provenance.

    Same口径 as main._msg_dedup_key: message_id > client_id >
    item_list[0].msg_id > seq, each rendered as ``field:value``.  Returns
    ``""`` when no usable key is present.  Kept in lockstep with the dedup
    helper so provenance and dedup never disagree on message identity.
    """
    if not isinstance(msg, dict):
        return ""
    dedup_key = _main_attr("_msg_dedup_key", None)
    if callable(dedup_key):
        key = dedup_key(msg)
        return str(key) if key else ""
    # Fallback: main not yet imported — mirror the exact same priority.
    for field in ("message_id", "client_id"):
        val = msg.get(field)
        if val:
            return f"{field}:{val}"
    items = msg.get("item_list")
    if isinstance(items, list) and items and isinstance(items[0], dict):
        val = items[0].get("msg_id")
        if val:
            return f"item_msg_id:{val}"
    val = msg.get("seq")
    if val:
        return f"seq:{val}"
    return ""



def _extract_ref_text(msg: dict) -> str:
    """Extract the quoted message body from a WeChat reference reply.

    Location compat: ``item.ref_msg`` (iLink MessageItem standard), else
    top-level ``msg.ref_msg`` / ``msg.refer_msg``. Body resolution:
    ``ref_msg.message_item`` (dict) → text_item.text / voice_item.text /
    file_item.file_name (image-only → ``[图片]``), else ``ref_msg.title``.
    Sanitised with ``_sanitize_prompt_at_paths`` (no @path injection) and
    truncated to ``_REF_TEXT_MAX`` with a trailing ellipsis.
    """
    if not isinstance(msg, dict):
        return ""
    ref = None
    item_list = msg.get("item_list")
    if isinstance(item_list, list):
        for item in item_list:
            if isinstance(item, dict) and isinstance(item.get("ref_msg"), dict):
                ref = item["ref_msg"]
                break
    if ref is None and isinstance(msg.get("ref_msg"), dict):
        ref = msg["ref_msg"]
    if ref is None and isinstance(msg.get("refer_msg"), dict):
        ref = msg["refer_msg"]
    if not ref:
        return ""

    body = ""
    nested = ref.get("message_item")
    mi = nested if isinstance(nested, dict) else {}
    if mi:
        raw_ti = mi.get("text_item")
        ti = raw_ti if isinstance(raw_ti, dict) else {}
        body = ti.get("text") if isinstance(ti.get("text"), str) else ""
        if not body:
            raw_vi = mi.get("voice_item")
            vi = raw_vi if isinstance(raw_vi, dict) else {}
            body = vi.get("text") if isinstance(vi.get("text"), str) else ""
        if not body:
            raw_fi = mi.get("file_item")
            fi = raw_fi if isinstance(raw_fi, dict) else {}
            body = fi.get("file_name") if isinstance(fi.get("file_name"), str) else ""
        if not body:
            raw_ii = mi.get("image_item")
            if isinstance(raw_ii, dict):
                body = "[图片]"
        if not body:
            raw_vi = mi.get("video_item")
            if isinstance(raw_vi, dict):
                body = "[视频]"
    if not body:
        title = ref.get("title")
        body = title if isinstance(title, str) else ""
    body = body.strip()
    if not body:
        ref_mid = mi.get("msg_id") if mi else None
        if ref_mid is None or not str(ref_mid).strip():
            ref_mid = ref.get("msg_id")
        if ref_mid is not None:
            ref_mid_s = str(ref_mid).strip()
            if ref_mid_s:
                try:
                    body = lookup_ref_message(ref_mid_s).strip()
                except Exception:
                    logger.debug("引用消息 ID 索引查询失败", exc_info=True)
                    body = ""
    if not body:
        return ""

    # @path injection defence: sanitise against the session/extra roots.
    try:
        body = _main_attr("_sanitize_prompt_at_paths", _sanitize_prompt_at_paths)(
            body, _main_attr("get_session_dir", get_session_dir)()
        )
    except Exception:
        logger.debug("引用消息清洗失败，按原文截断处理", exc_info=True)
    body = body.replace("\r\n", "\n").replace("\r", "\n")
    body = _MULTI_NEWLINE_RE.sub("\n", body)
    if len(body) > _REF_TEXT_MAX:
        body = body[:_REF_TEXT_MAX] + "…"
    return body



def _format_ref_prompt(ref_text: str, user_text: str) -> str:
    """Prepend the quoted-message block to the user prompt."""
    return f"[引用消息]\n{ref_text}\n\n{user_text}"


# Native video understanding is only supported by the agy backend with a
# video-capable model (Gemini family / its default).  codex / grok / dsh / pig
# and the agy+Claude slot are hard-gated BEFORE any download — no attempt to
# adapt an unsupported backend.
_VIDEO_CAPABILITY_BACKEND = "agy"
_VIDEO_UNSUPPORTED_BACKEND_DETAIL = (
    "当前后端不支持视频理解，视频未下载。\n\n"
    "- 发送 `/backend agy` 切换到 agy（支持视频的 Gemini 模型）后再发视频。"
)
_VIDEO_UNSUPPORTED_MODEL_DETAIL = (
    "当前 agy 模型不支持视频理解，视频未下载。\n\n"
    "- 发送 `/model gemini-...` 切换到支持视频的 Gemini 模型后再发视频。"
)
_VIDEO_PREFS_READ_FAIL_DETAIL = (
    "偏好设置读取失败，视频未下载。\n\n"
    "- 发送 `/backend agy` 或 `/model ...` 重写偏好后再发视频。"
)


def _model_is_video_capable(model: str) -> bool:
    """Normalised model-family match for the agy video gate.

    ``""`` (empty pref → backend default Gemini) passes.  Otherwise the
    model is lowercased and split on ``/`` segments; the BASE model name is
    the first non-empty segment, with any ``vendor/`` prefix stripped and a
    trailing ``-suffix`` removed (``google/gemini-2.5-pro`` → ``gemini-2.5-pro``
    → ``gemini``).  The family must START with ``gemini`` — a model whose name
    merely CONTAINS the substring (``not-gemini``, ``my-gemini-x``) is
    refused.
    """
    model = str(model or "").strip().lower()
    if not model:
        return True
    # Take the last ``/`` segment (``vendor/model`` → ``model``), then the
    # root family token before the first ``-``.
    base = ""
    for seg in model.split("/"):
        seg = seg.strip()
        if seg:
            base = seg
    root = base.split("-", 1)[0]
    return root == "gemini"


def _video_prefs_snapshot(session_dir_fn, prefs_fn):
    """ONE snapshot read of the session ``prefs.json`` for the video gate.

    Resolution order (all inside ONE read of the same file):

    1. ``prefs.json`` genuinely MISSING (``FileNotFoundError``): resolve the
       SAME-SOURCE DEFAULTS (``prefs.default_prefs()`` → project backend +
       empty model = CLI default) — agy + default Gemini passes.  NEVER a
       second ``_get_backend()``/``load_prefs()`` re-read of the missing file.
    2. The file EXISTS: read it ONCE and parse it, then resolve the ACTIVE
       backend and the model in ``by_backend[backend]`` with ``prefs.py``'s
       own ``normalize_prefs`` / ``apply_memory_to_active`` — the SAME
       resolution ``load_prefs()`` uses, so a top-level Gemini value paired
       with a Claude active slot (``by_backend.agy.model = claude``) is
       caught (the stale top-level model never outlives the slot).
       - directory at the path, permission error, non-UTF-8 bytes, invalid
         JSON, or a JSON root that is not an object (``null`` / list / number)
         → ``broken=True``, the gate fails CLOSED.

    ``prefs.load_prefs()`` keeps its swallow-and-default behaviour for every
    other caller; this snapshot is the video gate's own single-read probe and
    nothing else changes.  The read never raises.
    """
    try:
        prefs_path = os.path.join(session_dir_fn(), "prefs.json")
        with open(prefs_path, "r", encoding="utf-8") as f:
            raw = f.read()
    except FileNotFoundError:
        d = default_prefs()
        return str(d.get("backend") or ""), str(d.get("model") or ""), False
    except (OSError, ValueError, UnicodeDecodeError):
        # OSError covers IsADirectoryError / PermissionError; ValueError covers
        # invalid JSON AND (as a subclass path) non-UTF-8 decode errors raised
        # by the text-mode read; UnicodeDecodeError is listed explicitly for
        # clarity (it is a ValueError subclass).
        return "", "", True
    try:
        data = json.loads(raw)
    except ValueError:
        return "", "", True
    if not isinstance(data, dict):
        # JSON root must be an object: null / list / number / string is broken.
        return "", "", True
    prefs = normalize_prefs(data)
    backend = prefs.get("backend") or _default_backend()
    apply_memory_to_active(prefs, backend)
    model = prefs.get("model")
    return (
        str(backend or ""),
        str(model or ""),
        False,
    )


def _video_capability_gate(load_prefs_fn) -> str | None:
    """Return the user-facing notice text when the current backend/model
    cannot understand video, else ``None``.

    The backend and model are resolved from ONE single-read snapshot of the
    session ``prefs.json`` (:func:`_video_prefs_snapshot`) — never a second
    ``os.path.isfile`` probe and never a second read.  Only ``agy`` natively
    supports video.  On agy, an EMPTY model pref uses the backend default
    (Gemini — passes); an explicit model must belong to the ``gemini`` FAMILY
    after normalisation (:func:`_model_is_video_capable` — ``not-gemini`` is
    refused, not passed).  Any other explicit model (``claude-*``, unknown
    names) is refused and the user is told to switch to a Gemini model.  A
    prefs.json that exists but cannot be read/decoded/parsed, or whose JSON
    root is not an object, fails CLOSED with a distinct read-failure notice.
    The snapshot read never raises, so ``_get_backend()`` cannot throw an
    uncaught exception ahead of the notice branch.
    """
    _sess_fn = _main_attr("get_session_dir", get_session_dir)
    _prefs_fn = load_prefs_fn if load_prefs_fn is not None else _main_attr(
        "load_prefs", load_prefs
    )
    backend_name, model, broken = _video_prefs_snapshot(_sess_fn, _prefs_fn)
    if broken:
        logger.warning("prefs.json 存在但读取/解析失败，视频门控 fail-closed")
        return _VIDEO_PREFS_READ_FAIL_DETAIL
    backend_name = str(backend_name or "").lower()
    if backend_name != _VIDEO_CAPABILITY_BACKEND:
        return _VIDEO_UNSUPPORTED_BACKEND_DETAIL
    if not _model_is_video_capable(model):
        return _VIDEO_UNSUPPORTED_MODEL_DETAIL
    return None


def _video_gate_notice(gate_detail: str) -> str:
    """Notice card for a video gated by backend/model capability."""
    return format_notice("当前后端不支持视频理解", gate_detail)


def _extract_msg_parts(msg: dict) -> tuple:
    """Extract (text, image_media, file_media, file_name, voice_text, has_voice, unsupported_types, media_count, image_count, video_count, ref_text, video_media, video_size, play_length, has_video, primary_kind, primary_media).

    ``has_video`` is an independent existence marker: True whenever ANY
    ``type == 5`` item appears, even with an empty ``video_item``/``media`` or
    a missing ``aes_key``.  ``primary_kind`` is the first attachment kind in
    original ``item_list`` order (``"image"`` / ``"file"`` / ``"video"`` /
    ``None``) — the single selector shared by the single-message path and
    batch Phase B/C so the download kind and the unpack kind can never
    diverge.  ``primary_media`` is the payload bound to the first attachment
    IN THE SAME PASS: once the first media item (image/file/video) is seen
    its kind locks — whether or not it carries a URL — and NO later
    same-type item ever replaces it (a bad first image + good second image
    never swaps the payload; the missing-information error card is emitted
    for the first attachment).  ``video_count`` accumulates EVERY type=5
    item on the same per-item basis as ``image_count``.
    """
    raw_items = msg.get("item_list") if isinstance(msg, dict) else []
    item_list = raw_items if isinstance(raw_items, list) else []
    ref_text = _extract_ref_text(msg)
    text = ""
    image_media = None
    file_media = None
    file_name = ""
    voice_text = ""
    has_voice = False
    has_video = False
    unsupported_types: list = []
    media_count = 0
    image_count = 0
    video_count = 0
    video_media = None
    video_size = None
    play_length = None
    # First-attachment lock: the FIRST media item by original item_list order
    # wins — kind, payload and filename bound in the SAME pass, regardless of
    # whether it carries a URL.  Later items never touch these slots.
    primary_kind = None
    primary_media = None
    locked = False
    for item in item_list:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type == 1 and not text:
            raw_ti = item.get("text_item")
            text_item = raw_ti if isinstance(raw_ti, dict) else {}
            raw_text = text_item.get("text")
            text = raw_text if isinstance(raw_text, str) else ""
        elif item_type == 2:
            media_count += 1
            image_count += 1
            if not locked:
                locked = True
                primary_kind = "image"
                raw_ii = item.get("image_item")
                image_item = raw_ii if isinstance(raw_ii, dict) else {}
                raw_media = image_item.get("media")
                media = raw_media if isinstance(raw_media, dict) else {}
                # Payload is the first image's media ONLY when it carries a
                # URL; otherwise it stays None (locked kind reports missing
                # information) and no later image supplies it.
                if media.get("encrypt_query_param") or media.get("full_url"):
                    primary_media = media
                image_media = primary_media
        elif item_type == 3 and not has_voice:
            # Voice: WeChat transcribes to text server-side (voice_item.text).
            # Only passthrough the text — no silk decode / no ASR (dmit 1c965Mi).
            raw_vi = item.get("voice_item")
            voice_item = raw_vi if isinstance(raw_vi, dict) else {}
            raw_vt = voice_item.get("text")
            voice_text = raw_vt if isinstance(raw_vt, str) else ""
            has_voice = True
        elif item_type == 4:
            media_count += 1
            if not locked:
                locked = True
                primary_kind = "file"
                raw_fi = item.get("file_item")
                fi = raw_fi if isinstance(raw_fi, dict) else {}
                raw_media = fi.get("media")
                media = raw_media if isinstance(raw_media, dict) else {}
                if media.get("encrypt_query_param") or media.get("full_url"):
                    primary_media = media
                file_media = primary_media
                raw_fn = fi.get("file_name")
                file_name = raw_fn if isinstance(raw_fn, str) else ""
        elif item_type == 5:
            # Video: iLink sends video_item with encrypted media (same
            # structure as image/file media) plus optional video_size /
            # play_length metadata.  ANY type=5 item — even one whose
            # video_item/media is empty or lacks aes_key — sets the
            # independent has_video marker so downstream classification,
            # slash-command protection and the gate run on it (never a
            # silent skip / control-command fallback).
            media_count += 1
            video_count += 1
            has_video = True
            if not locked:
                locked = True
                primary_kind = "video"
                raw_vi = item.get("video_item")
                video_item = raw_vi if isinstance(raw_vi, dict) else {}
                raw_media = video_item.get("media")
                media = raw_media if isinstance(raw_media, dict) else {}
                # Always keep the marker — even when empty — so routing
                # recognises a valid video message and replies with the
                # error card (prepare_media_validation) with zero download.
                primary_media = media if isinstance(media, dict) else {}
                video_media = primary_media
                raw_size = video_item.get("video_size")
                video_size = raw_size if isinstance(raw_size, (int, float)) else None
                raw_len = video_item.get("play_length")
                play_length = raw_len if isinstance(raw_len, (int, float)) else None
        elif item_type not in (1, 2, 3, 4):
            unsupported_types.append(item_type)
    return (
        text, image_media, file_media, file_name, voice_text, has_voice,
        unsupported_types, media_count, image_count, video_count, ref_text,
        video_media, video_size, play_length, has_video, primary_kind,
        primary_media,
    )


def _fill_media_provenance(item, msg: dict):
    """Attach source_msg_id / transcript to a freshly built MediaItem."""
    if item is None:
        return item
    kw = {}
    if not item.source_msg_id:
        kw["source_msg_id"] = _source_msg_id(msg)
    if kw:
        try:
            return _dc_replace(item, **kw)
        except Exception:
            pass
    return item


def _record_media(rec, item) -> None:
    """Append one MediaItem to the current turn record (seam 3)."""
    if rec is not None and item is not None:
        rec.media_items.append(item)


def _record_source_msg_ids(rec, msgs) -> None:
    """Collect de-duplicated, order-preserving source_msg_ids for ingest."""
    if rec is None:
        return
    existing = list(getattr(rec, "source_msg_ids", ()) or ())
    seen = set(existing)
    for m in msgs:
        sid = _source_msg_id(m)
        if sid and sid not in seen:
            seen.add(sid)
            existing.append(sid)
    try:
        rec.source_msg_ids = existing
    except Exception:
        pass  # frozen/legacy record: best-effort only


def _record_inbound_ref_ids(msg: dict, parts: tuple) -> None:
    """Index inbound ``message_id`` and item ``msg_id`` for quote-by-id lookup.

    The summary follows the SAME first-attachment selector as the download
    path (``primary_kind``, parts[15]) — strictly by that kind, never by the
    ``has_video`` existence marker (a video after an image/file is indexed as
    the FIRST kind, and an image after a file is indexed as ``[文件]``).
    """
    if not isinstance(msg, dict) or not parts:
        return
    if tavern_rp.is_rp_mode_active():
        return
    text, image_media, file_media, file_name, voice_text, has_voice = parts[:6]
    image_count = parts[8] if len(parts) > 8 else 0
    video_media = parts[11] if len(parts) > 11 else None
    has_video = parts[14] if len(parts) > 14 else (video_media is not None)
    primary_kind = parts[15] if len(parts) > 15 else None
    summary = text.strip() if isinstance(text, str) else ""
    if is_rp_api_key_command(summary):
        return
    if not summary:
        # Strictly follow ``primary_kind`` (the FIRST attachment kind): a
        # file followed by an image with no text indexes as ``[文件]``, never
        # ``[图片]`` (image_count>0 must not outrank the primary file kind).
        if primary_kind == "video":
            summary = "[视频]"
        elif primary_kind == "image":
            summary = "[图片]"
        elif primary_kind == "file":
            fname = file_name.strip() if isinstance(file_name, str) else ""
            summary = f"[文件] {fname}" if fname else "[文件]"
        elif image_media is not None or image_count > 0:
            # No locked primary kind (defensive fallback for legacy parts
            # tuples): only THEN do the existence markers decide.
            summary = "[图片]"
        elif file_media is not None or (isinstance(file_name, str) and file_name.strip()):
            fname = file_name.strip() if isinstance(file_name, str) else ""
            summary = f"[文件] {fname}" if fname else "[文件]"
        elif has_voice:
            vt = voice_text.strip() if isinstance(voice_text, str) else ""
            summary = f"[语音] {vt}" if vt else "[语音]"
    if not summary:
        return

    seen: set[str] = set()
    ids: list[str] = []
    top_mid = msg.get("message_id")
    if top_mid is not None:
        s = str(top_mid).strip()
        if s and s not in seen:
            seen.add(s)
            ids.append(s)
    item_list = msg.get("item_list")
    if isinstance(item_list, list):
        for item in item_list:
            if isinstance(item, dict):
                imid = item.get("msg_id")
                if imid is not None:
                    s = str(imid).strip()
                    if s and s not in seen:
                        seen.add(s)
                        ids.append(s)
    if ids:
        try:
            record_ref_messages([(mid, summary) for mid in ids])
        except Exception:
            logger.debug("record_ref_messages failed on inbound", exc_info=True)


async def _process_message_impl(client: ILinkClient, msg: dict) -> None:
    """Message body of process_message (runs under the progress watcher).

    Same contract as before: early returns are fine — the caller's finally
    cancels the progress watcher on every path.
    """
    try:
        if "_batch_msgs" in msg:
            await _process_batch_body(
                client,
                msg["_batch_msgs"],
                split_notice=msg.get("_split_notice", ""),
            )
        else:
            await _process_message_body(client, msg)
    except (ValueError, OSError) as e:
        from_user = msg.get("from_user_id", "")
        context_token = msg.get("context_token", "")
        logger.exception("工作区异常 from=%s: %s", from_user, e)
        if from_user and context_token:
            err_res = await _main_attr("send_to_user", send_to_user)(
                client,
                format_error("工作区异常", "工作区标记异常，请检查工作区 `.workspace` 标记后重试。"),
                context_token=context_token,
                to_user=from_user,
                queue_on_failure=False,
            )
            rec = _current_rec()
            if rec is not None:
                rec.send_ok = _main_attr("send_succeeded", send_succeeded)(err_res)



async def _process_batch_body(
    client: ILinkClient,
    batch_msgs: list,
    *,
    split_notice: str = "",
) -> None:
    """Process a coalesced batch of normal messages (single-user BOT)."""
    _send_to_user = _main_attr("send_to_user", send_to_user)
    _gate_and_run = _main_attr("gate_and_run", _main_attr("gate_and_run"))
    _get_session_dir = _main_attr("get_session_dir", get_session_dir)
    _flush = _main_attr("flush_pending_replies", flush_pending_replies)
    _notify = _main_attr("maybe_notify_admin", maybe_notify_admin)
    if not batch_msgs:
        return
    latest_msg = batch_msgs[-1]
    from_user = latest_msg.get("from_user_id", "")
    context_token = latest_msg.get("context_token", "")
    if not context_token:
        return

    rec = _current_rec()
    if rec is not None:
        rec.rp_turn = tavern_rp.is_rp_mode_active()
        # v1.18.0: provenance set for idempotent ingest (all batch messages).
        _record_source_msg_ids(rec, batch_msgs)
        # Batch raw text: the user's own text across each message, extracted
        # with the same parts parser used downstream (quote/media excluded).
        raw_texts = []
        for _m in batch_msgs:
            if isinstance(_m, dict):
                try:
                    _t = _extract_msg_parts(_m)[0]
                except Exception:
                    _t = ""
                if _t:
                    raw_texts.append(_t)
        if raw_texts:
            rec.raw_user_text = "\n".join(raw_texts)
    # Batch媒体清单登记在每消息下载成功后进行（见下），此处不再预登记。

    remember_context_token(context_token, from_user)
    await _flush(client, context_token=context_token)
    await _notify(
        lambda t: _send_to_user(client, t, context_token=context_token, to_user=from_user),
        from_user,
    )

    if split_notice:
        await _send_to_user(
            client,
            split_notice,
            context_token=context_token,
            to_user=from_user,
        )

    if len(batch_msgs) == 1:
        await _process_message_body(client, batch_msgs[0])
        return

    session_dir = _get_session_dir()
    extra_roots = inbound_media.resolve_authorized_add_dirs()

    parts: list[str] = []
    rp_replies: list[str] = []
    errors: list[str] = []
    has_text = False
    image_count = 0
    file_count = 0
    video_count = 0
    video_notice = ""
    has_multi_media = False

    # ---- Phase A: 顺序预解析 + token 推进（零并发） ----------------------------
    # 下载协程绝不触碰全局状态；remember_context_token 仍按消息原序单线程推进，
    # 与串行版 100% 一致（红线 2）。
    prepared: list[dict] = []
    for m in batch_msgs:
        m_ctx = m.get("context_token", "")
        if m_ctx:
            remember_context_token(m_ctx, from_user)
        parts_m = _extract_msg_parts(m)
        _record_inbound_ref_ids(m, parts_m)
        text, image_media, file_media, file_name, voice_text, has_voice, _, media_count, _ic, _vc, ref_text, video_media, video_size, _pl, has_video, primary_kind, primary_media = parts_m
        if media_count > 1:
            has_multi_media = True
            logger.info("批量多附件消息 from=%s count=%d", from_user, media_count)
        # The FIRST attachment kind by original item_list order — the single
        # selector shared by Phase B (queue) and Phase C (unpack); both always
        # download AND unpack the same kind, so a 5-tuple is never unpacked as
        # a 4-tuple and neither attachment is silently dropped.
        p_kind = primary_kind if primary_kind in ("image", "file", "video") else None
        # Primary media dict bound to the primary kind IN THE SAME extraction
        # pass (parts[15]): a type=5 item with an empty media still yields {}
        # — kept so validation/gate run, not skipped — and a first attachment
        # without a usable media dict yields None, which validation reports as
        # missing information for THAT kind (never a silent pass, never a
        # fallback to a later same-type attachment).
        p_media = primary_media if p_kind is not None else None
        prepared.append({
            "text": text, "image": image_media, "file": file_media,
            "file_name": file_name, "voice": voice_text,
            "has_voice": has_voice, "kind": p_kind, "result": None,
            "ref": ref_text, "msg": m,
            "video": video_media, "video_size": video_size,
            "media": p_media, "has_video": has_video,
        })

    # ---- Phase B: unified media pipeline (Semaphore(3) + cancel drain) -------
    # download_media_batch owns the bounded concurrency, worker-thread write +
    # single-pass sha256, and the `except BaseException` cancel/gather drain for
    # relogin.  We keep results by original index for Phase C's ordered assembly.
    # A message with a primary attachment kind is ALWAYS evaluated (gate /
    # validation first) — including videos with no aes_key or empty media,
    # which get an explicit error instead of a silent skip.
    media_indices = [i for i, p in enumerate(prepared) if p["kind"] is not None]
    specs = []
    for i in media_indices:
        p = prepared[i]
        kind = p["kind"]
        media = p["media"]
        if kind == "video":
            # 能力门控 + 校验在入下载队列前完成：未通过门控/校验的视频不入队、
            # 不下载（错误卡延到 Phase C 发给用户，不吞通知）。
            # ``None`` 让门控解析 main 上的实时（可能被 patch 的）load_prefs。
            gate = _video_capability_gate(None)
            if gate is not None:
                if not video_notice:
                    video_notice = _video_gate_notice(gate)
                logger.info("批量视频被能力门控拦截 from=%s，未入下载队列", from_user)
                p["blocked"] = "gate"
                continue
            prepared[i]["blocked"] = inbound_media.prepare_media_validation("video", media)
            if prepared[i]["blocked"] is not None:
                continue
            p["queued"] = True
            specs.append(("video", media, p["file_name"], p.get("video_size")))
            continue
        # image / file: validation BEFORE queueing (missing aes_key → explicit
        # error in Phase C, zero download — never a silent skip).
        prepared[i]["blocked"] = inbound_media.prepare_media_validation(kind, media)
        if prepared[i]["blocked"] is not None:
            continue
        p["queued"] = True
        specs.append((kind, media, p["file_name"]))
    outcomes = await inbound_media.download_media_batch(
        client, session_dir, specs,
        concurrency=_BATCH_MEDIA_DOWNLOAD_CONCURRENCY,
    )
    # Align by spec order (only queued specs downloaded).  ``queued`` is set
    # exactly when the spec was appended, so it is the reliable "was queued"
    # discriminator (result is None otherwise).
    queued = [i for i in media_indices if prepared[i].get("queued")]
    for i, outcome in zip(queued, outcomes):
        prepared[i]["result"] = outcome

    # ---- Phase C: 严格按原始下标 0..N-1 组装 ----------------------------------
    for p in prepared:
        text = p["text"]
        image_media = p["image"]
        file_media = p["file"]
        file_name = p["file_name"]
        voice_text = p["voice"]
        has_voice = p["has_voice"]
        ref_text = p["ref"]
        # Normalise the user's own text with the quoted block prefixed so the
        # model sees `[引用消息]\n...\n\n<user text>` no matter which media
        # branch the message takes.
        user_text = text.strip()
        if user_text:
            user_text = _main_attr("_sanitize_prompt_at_paths", _sanitize_prompt_at_paths)(
                user_text, session_dir, extra_roots=extra_roots
            )
        if ref_text:
            composed = _format_ref_prompt(ref_text, user_text) if user_text else f"[引用消息]\n{ref_text}\n"
        else:
            composed = user_text
        kind = p["kind"]
        if kind in ("image", "file", "video"):
            # Gate-blocked video: notice already collected in video_notice in
            # Phase B; the composed caption of THIS message is still delivered
            # alongside the batch prompt (不丢附言), so the message is not
            # skipped here — only its download is skipped.
            if kind == "video" and p.get("blocked") == "gate":
                if composed:
                    parts.append(composed)
                    has_text = True
                continue
            # Validation blocked (missing aes_key / URL / empty media): explicit
            # error, zero download — never a silent skip, and the composed
            # caption of THIS message is still delivered alongside it.
            if p.get("blocked") is not None:
                if kind == "video":
                    errors.append("部分视频信息不完整，请重新发。")
                elif kind == "image":
                    logger.warning("批量图片缺少 aes_key/URL from=%s", from_user)
                    errors.append("部分图片信息不完整，请重新发送。")
                else:
                    logger.warning("批量文件缺少 aes_key/URL from=%s", from_user)
                    errors.append("部分文件信息不完整，请重新发送。")
                if composed:
                    parts.append(composed)
                    has_text = True
                continue
            if not p.get("queued") or p["result"] is None:
                # Not queued and not blocked: defensive — treat as an error,
                # keep the caption so the user's text is never dropped.
                if kind == "video":
                    errors.append("部分视频没处理好，请重新发。")
                elif kind == "image":
                    errors.append("部分图片没处理好，请重新发。")
                else:
                    errors.append("部分文件没处理好，请重新发。")
                if composed:
                    parts.append(composed)
                    has_text = True
                continue
            try:
                res = p["result"]
                # A failed download stores the exception object itself. Raise it
                # BEFORE tuple-unpacking, otherwise unpacking a BaseException
                # raises TypeError and the real error (e.g. ValueError "过大")
                # is swallowed. Non-Exception BaseExceptions (CancelledError,
                # KeyboardInterrupt) propagate outward instead of being eaten
                # by the `except Exception` below.
                if isinstance(res, BaseException):
                    raise res
                if kind == "video":
                    # Video downloads return the 5-tuple — unpack 5, never 4.
                    save_path, nbytes, ext, _sha, item = res
                else:
                    save_path, nbytes, ext, item = res
                item = _fill_media_provenance(item, p["msg"])
                _record_media(rec, item)
                if tavern_rp.is_rp_mode_active() and kind in ("image", "file"):
                    rp_reply = await tavern_rp.try_handle_rp_media(
                        save_path, file_name=file_name, kind=kind,
                        caption=text.strip(), session_dir=session_dir,
                    )
                    if rp_reply is not None:
                        rp_replies.append(rp_reply)
                        if composed:
                            parts.append(composed)
                            has_text = True
                        continue
                if kind == "video":
                    logger.info("批量视频已保存 %s (%d bytes, ext=%s)", _redact_live_key(save_path), nbytes, ext)
                    video_count += 1
                elif kind == "image":
                    logger.info("批量图片已保存 %s (%d bytes, ext=%s)", _redact_live_key(save_path), nbytes, ext)
                    image_count += 1
                else:
                    logger.info("批量文件已保存 %s (%d bytes)", _redact_live_key(save_path), nbytes)
                    file_count += 1
                if composed:
                    parts.append(composed)
                    has_text = True
                if kind == "file":
                    safe_orig_name = _main_attr("_sanitize_display_filename", lambda s: s)(file_name)
                    if safe_orig_name:
                        parts.append(f"[附件（原文件名：{safe_orig_name}）: @{save_path}]")
                    else:
                        parts.append(f"@{save_path}")
                else:
                    parts.append(f"@{save_path}")
            except Exception as e:
                logger.exception("批量%s下载/解密失败: %s", kind, e)
                if kind == "video":
                    if isinstance(e, ValueError) and "过大" in str(e):
                        errors.append("部分视频太大，发不进来。")
                    else:
                        errors.append("部分视频没处理好，请重新发。")
                elif kind == "image":
                    if isinstance(e, ValueError) and "过大" in str(e):
                        errors.append("部分图片太大，发不进来。")
                    else:
                        errors.append("部分图片没处理好，请重新发。")
                else:
                    if isinstance(e, ValueError) and "过大" in str(e):
                        errors.append("部分文件太大，发不进来。")
                    else:
                        errors.append("部分文件没处理好，请重新发。")
                # 不丢附言：下载/解密失败时本条消息的附言独立保留，不受整批
                # has_text 影响（排在另一条文字后的失败附件也必须送达附言）。
                if composed:
                    parts.append(composed)
                    has_text = True
        elif has_voice:
            if voice_text.strip():
                vtext = voice_text.strip()
                # Voice is a media item too (transcript, no file): record it
                # with provenance so batch turns match the single-message path.
                _vitem = _fill_media_provenance(
                    inbound_media.MediaItem(kind="voice", transcript=vtext), p["msg"]
                )
                _record_media(rec, _vitem)
                parts.append(_format_ref_prompt(ref_text, vtext) if ref_text else vtext)
                has_text = True
        elif composed or (text.strip() or ref_text):
            if composed:
                parts.append(composed)
                has_text = True

    if rp_replies:
        _active_run = _main_attr("_active_run", None)
        if _active_run is not None:
            _active_run.in_reply_phase = True
        rp_text = "\n\n".join(rp_replies)
        if not parts and errors:
            rp_text += "\n\n注意：" + "；".join(errors)
        rp_sent = await _send_to_user(client, rp_text, context_token=context_token, to_user=from_user)
        if rec is not None:
            rec.send_ok = _main_attr("send_succeeded", send_succeeded)(rp_sent)
        if not parts:
            return

    if not parts:
        _active_run = _main_attr("_active_run", None)
        if _active_run is not None:
            _active_run.in_reply_phase = True
        if video_notice and errors:
            fail_text = video_notice + "\n\n注意：" + "；".join(errors)
        elif video_notice:
            fail_text = video_notice
        else:
            fail_text = format_error("消息处理失败", errors[0] if errors else "未能解析出有效内容，请重新发送。")
        fail_res = await _send_to_user(
            client,
            fail_text,
            context_token=context_token,
            to_user=from_user,
        )
        if rec is not None:
            rec.send_ok = _main_attr("send_succeeded", send_succeeded)(fail_res)
        return

    if not has_text and image_count > 0 and file_count == 0 and video_count == 0:
        prompt = (
            f"请结合以下按时间顺序发送的共 {image_count} 张图片，综合描述或分析它们的内容：\n"
            + "\n".join(parts)
        )
    else:
        prompt = (
            "以下是用户按时间顺序连续发送的多条消息，后面的消息可能更正或补充前面的内容，"
            "请结合全部内容（如有冲突以后面为准）一次性回答：\n"
            + "\n".join(parts)
        )

    logger.info(
        "批量合并执行 from=%s msgs=%d images=%d files=%d has_text=%s",
        from_user, len(batch_msgs), image_count, file_count, has_text,
    )
    result = await _gate_and_run(client, from_user, context_token, prompt)
    if result is None:
        # Dangerous-command confirmation was triggered by another message in
        # this batch: the gate sent its own confirm card, but the collected
        # video gate notice AND the accumulated validation errors must NOT be
        # swallowed by the early return (不吞通知、不丢错误).
        if video_notice or errors:
            if video_notice and errors:
                extra_text = video_notice + "\n\n注意：" + "；".join(errors)
            elif video_notice:
                extra_text = video_notice
            else:
                extra_text = "注意：" + "；".join(errors)
            await _send_to_user(
                client, extra_text,
                context_token=context_token, to_user=from_user,
            )
        return
    reply, artifacts = result
    extra_texts = _extract_extra_texts(result)
    multi_media_notice = (
        "单次消息仅处理首个附件，其余附件（图片/视频）已忽略，请分条发送。\n\n"
        if has_multi_media
        else ""
    )
    # Gate/error notices must reach the user even when text/images succeeded
    # alongside blocked videos (不吞通知、不丢附言)。
    notice_prefix = (video_notice + "\n\n") if video_notice else ""
    err_prefix = ("注意：" + "；".join(errors) + "\n\n") if errors else ""
    _active_run = _main_attr("_active_run", None)
    if _active_run is not None:
        _active_run.in_reply_phase = True
    _send_ok_fn_batch = _main_attr("send_succeeded", send_succeeded)
    _send_ok = await _send_bubbles_in_order(
        _send_to_user,
        _send_ok_fn_batch,
        client,
        multi_media_notice + notice_prefix + err_prefix + reply,
        extra_texts,
        context_token=context_token,
        to_user=from_user,
    )
    if rec is not None:
        rec.send_ok = _send_ok
    if _send_ok:
        logger.info("回复已发送到 %s", from_user)
    else:
        logger.warning("回复发送失败到 %s（已入待发队列）", from_user)
    await _main_attr("send_artifacts_back", send_artifacts_back)(client, from_user, context_token, artifacts)



async def _process_message_body_inner(client: ILinkClient, msg: dict) -> None:
    """Inner implementation of _process_message_impl."""
    _send_to_user = _main_attr("send_to_user", send_to_user)
    _gate_and_run = _main_attr("gate_and_run", _main_attr("gate_and_run"))
    _run_llm_with_guard = _main_attr("_run_llm_with_guard", _main_attr("_run_llm_with_guard"))
    _get_session_dir = _main_attr("get_session_dir", get_session_dir)
    _flush = _main_attr("flush_pending_replies", flush_pending_replies)
    _notify = _main_attr("maybe_notify_admin", maybe_notify_admin)
    _sanitize = _main_attr("_sanitize_prompt_at_paths", _sanitize_prompt_at_paths)
    _send_artifacts = _main_attr("send_artifacts_back", send_artifacts_back)
    _send_ok_fn = _main_attr("send_succeeded", send_succeeded)
    _cfg = _main_attr("config", config)
    _prepare_media_validation = _main_attr("prepare_media_validation", inbound_media.prepare_media_validation)

    from_user = msg.get("from_user_id", "")
    context_token = msg.get("context_token", "")

    parts_m = _extract_msg_parts(msg)
    _record_inbound_ref_ids(msg, parts_m)
    text, image_media, file_media, file_name, voice_text, has_voice, unsupported_types, media_count, _ic, _vc, ref_text, video_media, video_size, _play_length, has_video, primary_kind, primary_media = parts_m
    # Media-existence marker for the pending-confirm decision: an attachment
    # whose payload is missing (bad first image/file) is STILL media, so a
    # pending danger confirmation must not turn it into a "pure text cancel"
    # and return before the first-kind error card is delivered (oracle #1).
    # Driven by the locked primary kind (or the independent has_video marker).
    has_media = bool(primary_kind)
    # Single attachment selector (original item_list order): the case branches
    # below follow this kind so single/batch agree on WHICH attachment wins.
    # ``primary_media`` (parts[15]) is the payload bound to the primary kind
    # IN THE SAME extraction pass — a first attachment without a usable media
    # dict yields None and validation reports missing information for THAT
    # kind; a later same-type attachment never supplies the payload and the
    # ``elif has_video`` fallback can never steal the selection.
    sel_kind = primary_kind if primary_kind in ("image", "file", "video") else None
    sel_media = primary_media if sel_kind is not None else None

    # Seam 3: enrich the current turn record with structured fields.  The
    # prompt (user_text) is filled in later once media/ref composition happens.
    rec = _current_rec()
    if rec is not None:
        rec.rp_turn = tavern_rp.is_rp_mode_active()
        # v1.18.0: provenance set for idempotent ingest (single message).
        _record_source_msg_ids(rec, [msg])
        rec.raw_user_text = text
        rec.user_text = text
        # S2: is_control_cmd is set ONLY when the message actually enters the
        # control-command branch (slash interception / pending-confirm消费).
        # A slash-PREFIXED caption riding on a video/image message goes through
        # the normal media Q&A flow and must stay ingestible with memory on —
        # the flag is NOT pre-set here just because the text starts with "/".

    if not context_token:
        logger.warning(
            "Message from %s has no context_token, cannot reply", from_user
        )
        return

    # ---- Admin notification (update available, etc.) ----
    # Token tracking + outbox flush: single-user BOT, so this message's
    # context_token is the freshest address we have.
    remember_context_token(context_token, from_user)
    await _flush(client, context_token=context_token)
    await _notify(
        lambda text: _send_to_user(
            client, text, context_token=context_token, to_user=from_user
        ),
        from_user,
    )

    # Model-facing text: prefix the quoted-message block when present.
    # Slash detection / confirm matching still use the raw user text above.
    prompt_text = text
    if ref_text:
        prompt_text = (
            _format_ref_prompt(ref_text, text.strip())
            if text.strip()
            else f"[引用消息]\n{ref_text}"
        )

    # ---- Pending dangerous prompt confirmation ----
    # 确认匹配用文本或语音转写（语音消息也可以回确认口令）
    reply_text = text.strip() or voice_text.strip()
    cancelled_notice = ""
    pending = _get_pending_confirm()
    # S2: the control-command flag is set ONLY on the branches that actually
    # consume/execute the control flow (confirm token, explicit cancel, or the
    # slash-interception branch below) — never pre-set for a slash-PREFIXED
    # caption that rides on media and takes the normal media Q&A path.
    if pending:
        # A live pending slot forces the control path for EVERY inbound message
        # (main._inspect_inbound_msg classifies it as control too), so this
        # message genuinely enters the control-command flow.
        expired = time.time() >= pending.expire_at
        if not expired:
            if rec is not None:
                rec.is_control_cmd = True
        if not expired and reply_text.lower() == _cfg.confirm_token.lower():
            # User confirmed → run pending prompt, send reply, return
            logger.info("[AUDIT] user=%s confirmed dangerous prompt", from_user)
            # 先清再执行：执行异常也不能让陈旧 pending 被后续消息误触发。
            # 直接就地写 main 单槽，不做跨帧快照/回写；guard 执行期间若有新
            # 危险命令写入 pending_confirm，这里不会覆盖它（oracle 反例探针）。
            _set_pending_confirm(None)
            # S3: any message that consumes a pending slot must never be
            # ingested — especially the confirm token ("y"/"n") and the
            # wipe action, which must not write back into a just-cleared store.
            if rec is not None:
                rec.consumed_pending_confirm = True
                rec.is_control_cmd = True
            if has_media:
                logger.info("确认回复携带媒体，媒体部分被忽略 from=%s", from_user)
                # S3: never archive media that arrived on a consuming message.
                if rec is not None:
                    rec.media_items = []
            if getattr(pending, "action", "llm") == "memory_wipe":
                # Local, backend-independent memory wipe: NEVER call the LLM.
                logger.info("[AUDIT] user=%s confirmed /memory wipe", from_user)
                from .memory import execute_memory_wipe
                reply = await asyncio.to_thread(execute_memory_wipe)
                result = await _send_to_user(
                    client, reply, context_token=context_token, to_user=from_user
                )
                if rec is not None:
                    rec.send_ok = _send_ok_fn(result)
                if _send_ok_fn(result):
                    logger.info("回复已发送到 %s", from_user)
                else:
                    logger.warning("回复发送失败到 %s", from_user)
                return
            pending_res = await _run_llm_with_guard(
                client, from_user, context_token, pending.prompt,
            )
            reply, artifacts = pending_res
            pending_extra = _extract_extra_texts(pending_res)
            # Send reply
            _active_run = _main_attr("_active_run", None)
            if _active_run is not None:
                _active_run.in_reply_phase = True
            _send_ok = await _send_bubbles_in_order(
                _send_to_user,
                _send_ok_fn,
                client,
                reply,
                pending_extra,
                context_token=context_token,
                to_user=from_user,
            )
            if rec is not None:
                rec.send_ok = _send_ok
            if _send_ok:
                logger.info("回复已发送到 %s", from_user)
            else:
                logger.warning("回复发送失败到 %s", from_user)
            # Send artifacts
            await _send_artifacts(client, from_user, context_token, artifacts)
            return
        _set_pending_confirm(None)
        # S3: every consumption branch marks the turn as consumed so the
        # post-run hook cannot leak the cancel/expiry message into memory.
        if rec is not None:
            rec.consumed_pending_confirm = True
        if expired:
            # Expired: don't reply, continue normal flow
            logger.info("[AUDIT] user=%s pending expired, continue normal flow", from_user)
        elif has_media:
            # 用户发来新媒体内容：取消待确认并继续处理本条消息（不静默丢弃）
            logger.info("[AUDIT] user=%s cancelled pending by sending new media", from_user)
            if rec is not None:
                rec.is_control_cmd = True
                rec.media_items = []
            cancelled_notice = "已取消待确认的危险操作。\n\n"
        else:
            # User explicitly cancelled: reply cancelled, return
            logger.info("[AUDIT] user=%s cancelled dangerous prompt", from_user)
            if rec is not None:
                rec.is_control_cmd = True
            cancel_res = await _send_to_user(
                client,
                format_info("已取消"),
                context_token=context_token,
                to_user=from_user,
            )
            if rec is not None:
                rec.send_ok = _send_ok_fn(cancel_res)
            return

    # ---- Case 1: Message contains an image ----
    # Dispatch on ``sel_kind`` (the FIRST attachment kind by item_list order,
    # shared with batch Phase B/C) so single/batch always agree on which
    # attachment wins.  ``sel_media`` may be None (first attachment without a
    # usable media dict) or {} (empty-video message): the branch still runs and
    # validation reports the missing information for the selected kind — the
    # ``elif has_video`` fallback never steals the selection and a later
    # same-type attachment never supplies the payload.
    artifacts = []
    reply = ""
    extra_texts: tuple[str, ...] = ()
    # Declared here (before the media branches) so _video_fail's nonlocal
    # notices exist: the failure card consumes the applicable notices
    # (pending-cancel / multi-attachment) ONCE — folded into the first card and
    # cleared — and sets ``notices_sent`` so the unified exit below never
    # rebuilds or re-sends them.
    multi_media_notice = ""
    notices_sent = False
    if sel_kind == "image":
        # F10: use PreparedTurn as the discriminator — an invalid media item
        # yields a PreparedTurn with prompt=None, so gate_and_run is NEVER called.
        prepared = _prepare_media_validation("image", sel_media)
        if prepared is not None:
            reply = prepared.error_card or ""
            logger.warning("图片缺少 aes_key from=%s", from_user)
        else:
            try:
                # Unified inbound pipeline: worker-thread write + single-pass
                # sha256, no event-loop blocking, MediaItem for seam 3.
                session_dir = _get_session_dir()
                save_path, nbytes, ext, item = await inbound_media.download_and_save_media(
                    client, session_dir, "image", sel_media,
                )
                item = _fill_media_provenance(item, msg)
                _record_media(rec, item)
                logger.info(
                    "图片已保存 %s (%d bytes, ext=%s)",
                    _redact_live_key(save_path), nbytes, ext,
                )

                # Build prompt: user's caption if present, else default
                raw_caption = text.strip()
                rp_handled = False
                if tavern_rp.is_rp_mode_active():
                    rp_reply = await tavern_rp.try_handle_rp_media(
                        save_path, file_name="", kind="image", caption=raw_caption, session_dir=session_dir,
                    )
                    if rp_reply is not None:
                        _active_run = _main_attr("_active_run", None)
                        if _active_run is not None:
                            _active_run.in_reply_phase = True
                        notice = ("单次消息仅处理首个附件，其余附件（图片/视频）已忽略，请分条发送。\n\n" if media_count > 1 else "")
                        sent = await _send_to_user(client, cancelled_notice + notice + rp_reply, context_token=context_token, to_user=from_user)
                        cancelled_notice = ""
                        multi_media_notice = ""
                        notices_sent = True
                        if rec is not None:
                            rec.send_ok = _send_ok_fn(sent)
                        if not raw_caption and not ref_text:
                            return
                        extra_roots = inbound_media.resolve_authorized_add_dirs()
                        caption_prompt = (
                            _sanitize(raw_caption, session_dir, extra_roots=extra_roots)
                            if raw_caption
                            else ""
                        )
                        if ref_text:
                            caption_prompt = (
                                _format_ref_prompt(ref_text, caption_prompt)
                                if caption_prompt
                                else f"[引用消息]\n{ref_text}"
                            )
                        result = await _gate_and_run(client, from_user, context_token, caption_prompt)
                        if result is None:
                            return
                        reply, artifacts = result
                        extra_texts = _extract_extra_texts(result)
                        rp_handled = True
                if not rp_handled:
                    extra_roots = inbound_media.resolve_authorized_add_dirs()
                    prompt = (
                        _sanitize(raw_caption, session_dir, extra_roots=extra_roots)
                        if raw_caption
                        else "请描述这张图片的内容"
                    )
                    if ref_text:
                        prompt = _format_ref_prompt(ref_text, prompt)
                    full_prompt = f"{prompt} @{save_path}"
                    logger.info(
                        "识图 from=%s: %s @%s",
                        from_user,
                        redact_sensitive_text(prompt, session_dir),
                        _redact_live_key(save_path),
                    )
                    result = await _gate_and_run(client, from_user, context_token, full_prompt)
                    if result is None:
                        return
                    reply, artifacts = result
                    extra_texts = _extract_extra_texts(result)

            except Exception as e:
                # ilink 细节（aes_key / CDN / 字节数等）只写日志，不直出给用户
                logger.exception("图片下载/解密失败: %s", e)
                err_s = str(e)
                if isinstance(e, ValueError) and "过大" in err_s:
                    reply = format_error(
                        "文件太大了",
                        "图片太大，发不进来。请压缩后再发，或换成更小的图。",
                    )
                else:
                    reply = format_error("图片处理失败", "图片没处理好，请重新发。")

    # ---- Case 1.5: Message contains a file (non-image) ----
    elif sel_kind == "file":
        # F10: discriminator — missing aes_key => error card, no gate_and_run.
        prepared = _prepare_media_validation("file", sel_media)
        if prepared is not None:
            reply = prepared.error_card or ""
            logger.warning("文件缺少 aes_key from=%s", from_user)
        else:
            try:
                session_dir = _get_session_dir()
                save_path, nbytes, ext, item = await inbound_media.download_and_save_media(
                    client, session_dir, "file", sel_media, file_name,
                )
                item = _fill_media_provenance(item, msg)
                _record_media(rec, item)
                logger.info(
                    "文件已保存 %s (%d bytes)", _redact_live_key(save_path), nbytes,
                )

                raw_caption = text.strip()
                rp_handled = False
                if tavern_rp.is_rp_mode_active():
                    rp_reply = await tavern_rp.try_handle_rp_media(
                        save_path, file_name=file_name, kind="file", caption=raw_caption, session_dir=session_dir,
                    )
                    if rp_reply is not None:
                        _active_run = _main_attr("_active_run", None)
                        if _active_run is not None:
                            _active_run.in_reply_phase = True
                        notice = ("单次消息仅处理首个附件，其余附件（图片/视频）已忽略，请分条发送。\n\n" if media_count > 1 else "")
                        sent = await _send_to_user(client, cancelled_notice + notice + rp_reply, context_token=context_token, to_user=from_user)
                        cancelled_notice = ""
                        multi_media_notice = ""
                        notices_sent = True
                        if rec is not None:
                            rec.send_ok = _send_ok_fn(sent)
                        if not raw_caption and not ref_text:
                            return
                        extra_roots = inbound_media.resolve_authorized_add_dirs()
                        caption_prompt = (
                            _sanitize(raw_caption, session_dir, extra_roots=extra_roots)
                            if raw_caption
                            else ""
                        )
                        if ref_text:
                            caption_prompt = (
                                _format_ref_prompt(ref_text, caption_prompt)
                                if caption_prompt
                                else f"[引用消息]\n{ref_text}"
                            )
                        result = await _gate_and_run(client, from_user, context_token, caption_prompt)
                        if result is None:
                            return
                        reply, artifacts = result
                        extra_texts = _extract_extra_texts(result)
                        rp_handled = True
                if not rp_handled:
                    extra_roots = inbound_media.resolve_authorized_add_dirs()
                    prompt = (
                        _sanitize(raw_caption, session_dir, extra_roots=extra_roots)
                        if raw_caption
                        else "请分析这个文件"
                    )
                    if ref_text:
                        prompt = _format_ref_prompt(ref_text, prompt)
                    safe_orig_name = _main_attr("_sanitize_display_filename", lambda s: s)(file_name)
                    if safe_orig_name:
                        if raw_caption:
                            full_prompt = (
                                f"{prompt}\n\n"
                                f"[附件（原文件名：{safe_orig_name}）: @{save_path}]"
                            )
                        else:
                            full_prompt = (
                                f"{prompt} @{save_path} （原文件名：{safe_orig_name}）"
                            )
                    else:
                        full_prompt = f"{prompt} @{save_path}"
                    logger.info(
                        "文件分析 from=%s: %s @%s",
                        from_user,
                        redact_sensitive_text(prompt, session_dir),
                        _redact_live_key(save_path),
                    )
                    result = await _gate_and_run(client, from_user, context_token, full_prompt)
                    if result is None:
                        return
                    reply, artifacts = result
                    extra_texts = _extract_extra_texts(result)

            except Exception as e:
                # ilink 细节（aes_key / CDN / 字节数等）只写日志，不直出给用户
                logger.exception("文件下载/解密失败: %s", e)
                err_s = str(e)
                if isinstance(e, ValueError) and "过大" in err_s:
                    reply = format_error(
                        "文件太大了",
                        "文件太大，发不进来。请压缩后再发，或换成更小的文件。",
                    )
                else:
                    reply = format_error("文件处理失败", "文件没处理好，请重新发。")

    # ---- Case 1.7: Message contains a video (agy + video-capable model only) ----
    # Driven by the ONE-SHOT primary selection: when the first attachment is a
    # video (``sel_kind == "video"``) this branch runs even when its media dict
    # is empty or keyless (gate → validation → explicit error, zero download).
    # The ``has_video`` fallback only applies when the primary selection found
    # no media item at all — never steals a video-first selection, and never
    # pairs the primary kind with a later same-type payload.
    elif sel_kind == "video" or (has_video and sel_kind is None):
        # M5 unified failure exit.  EVERY per-video failure (capability gate,
        # missing fields, declared/streaming size cap, download/decrypt error)
        # goes through ONE helper: the notice/error card is delivered to the
        # user INDEPENDENTLY via _send_to_user — NEVER folded into the model
        # input where the model could swallow it.  If this message carries a
        # user caption (plus optional quote block), ONLY that sanitised caption
        # goes into ONE _gate_and_run; no caption → card only, zero download.
        async def _video_fail(card: str) -> bool:
            """Deliver *card* independently; run the caption (if any) once.

            Returns True when the caller must return early (no caption, or the
            caption's gate call requested a high-risk confirmation early exit).
            The card is always delivered BEFORE any such early return.
            """
            nonlocal reply, artifacts, extra_texts, cancelled_notice, multi_media_notice
            nonlocal notices_sent
            # M5: enter the reply phase BEFORE the first user-visible card send
            # — same anti-replay semantics as a normal reply (a mid-turn /stop
            # is still honoured): a same-user follow-up arriving while the card
            # is delivered but the caption is still processing must NOT be
            # coalesced into a re-batch that re-sends the failure card and
            # re-processes the caption.
            _active_run0 = _main_attr("_active_run", None)
            if _active_run0 is not None:
                _active_run0.in_reply_phase = True
            # M5 notice: this message cancelled a pending dangerous op, or
            # carries more than one attachment — the user must receive those
            # notices exactly once.  They ride THIS first card and are consumed
            # here in EVERY shape (no caption / caption / quote / high-risk
            # confirmation early exit below), so neither the unified exit nor a
            # later branch can repeat them and no early exit can drop them.
            if media_count > 1:
                multi_media_notice = (
                    "单次消息仅处理首个附件，其余附件（图片/视频）已忽略，请分条发送。\n\n"
                )
                logger.info("多附件消息 from=%s count=%d", from_user, media_count)
            _prefix = cancelled_notice + multi_media_notice
            _card_text = _prefix + card
            # Consumed once: cleared BEFORE the send so even a raising send can
            # never lead to a second delivery of the same notice.
            cancelled_notice = ""
            multi_media_notice = ""
            notices_sent = True
            _card_res = await _send_to_user(
                client, _card_text,
                context_token=context_token, to_user=from_user,
            )
            if rec is not None:
                rec.send_ok = _send_ok_fn(_card_res)
            _user_text = text.strip()
            if ref_text:
                _composed = (
                    _format_ref_prompt(ref_text, _user_text)
                    if _user_text else f"[引用消息]\n{ref_text}"
                )
            else:
                _composed = _user_text
            if not _composed:
                return True  # card already delivered; nothing else to do
            _session_dir = _get_session_dir()
            _extra_roots = inbound_media.resolve_authorized_add_dirs()
            _caption_prompt = _sanitize(_composed, _session_dir, extra_roots=_extra_roots)
            _res = await _gate_and_run(client, from_user, context_token, _caption_prompt)
            if _res is None:
                return True  # danger confirmation pending; card already delivered
            reply, artifacts = _res
            extra_texts = _extract_extra_texts(_res)
            return False

        # Capability gate FIRST: an unsupported backend/model gets a notice
        # card and the video is NEVER downloaded (no hard adaptation).
        # ``None`` makes the gate resolve the LIVE (possibly patched)
        # ``load_prefs`` from main — never a stale module-level binding.
        gate_detail = _video_capability_gate(None)
        if gate_detail is not None:
            logger.info(
                "视频被能力门控拦截 from=%s backend/model 不支持，未下载", from_user,
            )
            if await _video_fail(_video_gate_notice(gate_detail)):
                return
        else:
            # F10: missing aes_key / missing encrypt_query_param/full_url =>
            # error card, no gate_and_run, no plaintext fallback.
            prepared = _prepare_media_validation("video", sel_media)
            if prepared is not None:
                logger.warning("视频缺少 aes_key/下载地址 from=%s", from_user)
                if await _video_fail(prepared.error_card or ""):
                    return
            else:
                # M5: the try covers ONLY the download.  The success-path
                # model call is in the ``else`` below, so a gate/model error can
                # never be misread as a download failure and re-call the model.
                try:
                    session_dir = _get_session_dir()
                    save_path, nbytes, ext, _sha, item = (
                        await inbound_media.download_and_save_media(
                            client, session_dir, "video", sel_media,
                            video_size=video_size,
                        )
                    )
                    item = _fill_media_provenance(item, msg)
                    _record_media(rec, item)
                    logger.info(
                        "视频已保存 %s (%d bytes, ext=%s)", _redact_live_key(save_path), nbytes, ext,
                    )
                except Exception as e:
                    # ilink 细节（aes_key / CDN / 字节数等）只写日志，不直出给用户
                    logger.exception("视频下载/解密失败: %s", e)
                    err_s = str(e)
                    if isinstance(e, ValueError) and "过大" in err_s:
                        _mb = max(int(config.max_inbound_video_bytes), 1) / (1024 * 1024)
                        _mb_text = f"{_mb:g}"
                        card = format_error(
                            "文件太大了",
                            f"视频太大，发不进来（上限 {_mb_text} MB）。请压缩后再发。",
                        )
                    else:
                        card = format_error(
                            "视频处理失败",
                            "视频下载失败（网络错误），请重新发。",
                        )
                    if await _video_fail(card):
                        return
                else:
                    raw_caption = text.strip()
                    extra_roots = inbound_media.resolve_authorized_add_dirs()
                    prompt = (
                        _sanitize(raw_caption, session_dir, extra_roots=extra_roots)
                        if raw_caption
                        else "请读取并分析这个视频的内容"
                    )
                    if ref_text:
                        prompt = _format_ref_prompt(ref_text, prompt)
                    full_prompt = f"{prompt} @{save_path}"
                    logger.info(
                        "视频理解 from=%s: %s @%s",
                        from_user,
                        redact_sensitive_text(prompt, session_dir),
                        _redact_live_key(save_path),
                    )
                    result = await _gate_and_run(client, from_user, context_token, full_prompt)
                    if result is None:
                        return
                    reply, artifacts = result
                    extra_texts = _extract_extra_texts(result)

    # ---- Case 1.6: Voice message (text transcription passthrough) ----
    elif has_voice:
        if voice_text.strip():
            logger.info(
                "语音转文字 from=%s: %.100s",
                from_user,
                redact_sensitive_text(voice_text.strip(), _get_session_dir()),
            )
            vtext = voice_text.strip()
            # Voice transcription is a media item too (transcript, no file).
            _vitem = _fill_media_provenance(
                inbound_media.MediaItem(kind="voice", transcript=vtext), msg
            )
            _record_media(rec, _vitem)
            if ref_text:
                vtext = _format_ref_prompt(ref_text, vtext)
            result = await _gate_and_run(client, from_user, context_token, vtext)
            if result is None:
                return
            reply, artifacts = result
            extra_texts = _extract_extra_texts(result)
        else:
            # WeChat failed to transcribe the voice → ask user to type.
            reply = format_error("没听清语音", "请改成打字发。")
            logger.info("语音未识别出文字 from=%s", from_user)

    # ---- Case 2: Text-only message (original logic) ----
    else:
        if not text and not ref_text:
            # 不支持的消息类型（表情包、卡片等）：item_list 非空
            # 但没有可处理的文字/图片/语音/文件/视频时给用户一条提示；
            # 空 item_list 仍静默 return。
            if unsupported_types and not has_voice:
                logger.info(
                    "不支持的消息类型 from=%s types=%s", from_user, unsupported_types
                )
                _unsupported_res = await _send_to_user(
                    client,
                    (
                        format_notice('暂不支持该消息类型', '目前支持发送文字、图片、语音（需开启微信语音转文字）、文档文件和视频（仅限 agy 后端 + 支持视频的 Gemini 模型），暂不支持表情包或卡片消息。')
                    ),
                    context_token=context_token,
                    to_user=from_user,
                )
                if rec is not None:
                    rec.send_ok = _send_ok_fn(_unsupported_res)
            else:
                logger.debug("Skipping non-text message from %s", from_user)
            return

        safe_log_text = redact_sensitive_text(redact_rp_api_key_command(text), _get_session_dir())
        logger.info("收到消息 from=%s: %.100s", from_user, safe_log_text)

        # Slash command interception
        if text.lstrip().startswith("/"):
            logger.info("Slash command from=%s: %.200s", from_user, safe_log_text)
            # S2: the flag is set HERE — only when the message actually enters
            # the control-command branch.  A slash-prefixed caption that rode
            # on media never reaches this branch (the media cases above win).
            if rec is not None:
                rec.is_control_cmd = True
            _slash_ctx_tok = _SLASH_FLOW_CTX.set(
                {
                    "from_user": from_user,
                    "get_session_dir": _get_session_dir,
                    "run_llm_with_guard": _run_llm_with_guard,
                }
            )
            try:
                handled = await _handle_slash(
                    client,
                    text,
                    context_token,
                    stopped=bool(msg.get("_stopped_active_run")),
                    stopped_queued=int(msg.get("_stopped_queued_count") or 0),
                )
            finally:
                _SLASH_FLOW_CTX.reset(_slash_ctx_tok)
            if handled is _HANDLED:
                return
            if handled is None:
                # D class: passthrough — run CLI normally
                result = await _gate_and_run(client, from_user, context_token, prompt_text)
                if result is None:
                    return
                reply, artifacts = result
                extra_texts = _extract_extra_texts(result)
            elif isinstance(handled, (tuple, RunResult)):
                # /agent、/retry 等指令返回的执行结果（支持多气泡 extra_texts）
                if rec is not None and isinstance(handled, RunResult) and rec.run_result is None:
                    rec.run_result = handled
                    rec.backend = handled.backend or rec.backend
                reply, artifacts = handled
                extra_texts = _extract_extra_texts(handled)
            else:
                reply = handled
        else:
            result = await _gate_and_run(client, from_user, context_token, prompt_text)
            if result is None:
                return
            reply, artifacts = result
            extra_texts = _extract_extra_texts(result)

    # ---- Send reply via iLink ----
    # multi_media_notice was declared before the media branches; the video
    # failure exit consumed it (with any pending-cancel notice) into its first
    # card and set ``notices_sent`` — then it is NEVER rebuilt or re-sent here.
    # 多附件提示：单条消息只处理首个媒体项，其余忽略。
    if media_count > 1 and not notices_sent:
        multi_media_notice = (
            "单次消息仅处理首个附件，其余附件（图片/视频）已忽略，请分条发送。\n\n"
        )
        logger.info("多附件消息 from=%s count=%d", from_user, media_count)

    _active_run = _main_attr("_active_run", None)
    if _active_run is not None:
        _active_run.in_reply_phase = True
    _send_ok = await _send_bubbles_in_order(
        _send_to_user,
        _send_ok_fn,
        client,
        cancelled_notice + multi_media_notice + reply,
        extra_texts,
        context_token=context_token,
        to_user=from_user,
    )
    if rec is not None:
        rec.send_ok = _send_ok
    if _send_ok:
        logger.info("回复已发送到 %s", from_user)
    else:
        logger.warning("回复发送失败到 %s（已入待发队列）", from_user)

    # ---- Send artifacts back to WeChat ----
    await _send_artifacts(client, from_user, context_token, artifacts)


async def _process_message_body(client, msg):
    """Single entry point — no global copy-in / copy-back.

    All patchable dependencies and the ``pending_confirm`` slot are resolved
    live from ``wechatbridge.main`` inside the inner function.  Nothing is
    written back on exit, so a confirmation set by ``gate_and_run`` (or by a
    nested/new dangerous command during execution) always survives.
    """
    return await _process_message_body_inner(client, msg)


async def login_flow(client: ILinkClient) -> bool:
    """Perform QR code login flow.  Returns True on success."""
    _cfg = _main_attr("config", config)
    qrcode_str, qrcode_url = await client.get_qrcode()

    # Save QR code PNG from URL
    if qrcode_url:
        try:
            import qrcode as qrcode_lib_png

            qr = qrcode_lib_png.QRCode(border=2)
            qr.add_data(qrcode_url)
            qr.make(fit=True)
            im = qr.make_image()
            parent = os.path.dirname(os.path.abspath(_cfg.qrcode_png_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp_png = f"{_cfg.qrcode_png_path}.tmp.{os.getpid()}.{secrets.token_hex(6)}"
            qr_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            tmp_png_created = False
            try:
                pfd = os.open(tmp_png, qr_flags, 0o600)
                tmp_png_created = True
                with os.fdopen(pfd, "wb") as pf:
                    im.save(pf, format="PNG")
                os.chmod(tmp_png, 0o600)
                os.replace(tmp_png, _cfg.qrcode_png_path)
                tmp_png_created = False
            finally:
                if tmp_png_created:
                    try:
                        os.unlink(tmp_png)
                    except OSError:
                        pass
            logger.info(
                "二维码图片已保存到 %s", _cfg.qrcode_png_path
            )
        except Exception as e:
            logger.warning("保存二维码 PNG 失败: %s", e)

        # Write URL to file for external access (restrict permissions)
        try:
            parent = os.path.dirname(os.path.abspath(_cfg.qrcode_url_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp_url = f"{_cfg.qrcode_url_path}.tmp.{os.getpid()}.{secrets.token_hex(6)}"
            qr_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            tmp_url_created = False
            try:
                ufd = os.open(tmp_url, qr_flags, 0o600)
                tmp_url_created = True
                with os.fdopen(ufd, "w", encoding="utf-8") as f:
                    f.write(qrcode_url)
                os.chmod(tmp_url, 0o600)
                os.replace(tmp_url, _cfg.qrcode_url_path)
                tmp_url_created = False
            finally:
                if tmp_url_created:
                    try:
                        os.unlink(tmp_url)
                    except OSError:
                        pass
        except Exception as e:
            logger.warning("写入二维码 URL 文件失败: %s", e)

    logger.info(
        "请用手机微信扫描 %s 或下方二维码完成绑定",
        _cfg.qrcode_png_path,
    )

    try:
        # Render ASCII QR code for terminal scanning
        try:
            import qrcode as qrcode_lib

            qr = qrcode_lib.QRCode(border=1)
            qr.add_data(qrcode_url)
            qr.make(fit=True)
            buf = StringIO()
            qr.print_ascii(out=buf)
            ascii_art = buf.getvalue()
            logger.info("ASCII 二维码:\n%s", ascii_art)
        except Exception as e:
            logger.debug("无法渲染 ASCII 二维码: %s", e)

        logger.info("等待扫码...（超时 %d 秒）", _cfg.qrcode_poll_timeout)

        bot_token, baseurl = await client.poll_qrcode_status(
            qrcode_str,
            timeout=_cfg.qrcode_poll_timeout,
        )
        client.state.bot_token = bot_token
        client.state.baseurl = baseurl
        client.state.bound_at = int(time.time())
        client.state.save()
        logger.info("绑定成功！bot_token 已持久化")
        return True
    except TimeoutError:
        logger.error("扫码超时，退出")
        return False
    finally:
        # 无论成功、超时、取消还是异常，均清理二维码临时文件，避免遗留可复用的登录 URL / 图片
        for stale_path in (_cfg.qrcode_png_path, _cfg.qrcode_url_path):
            try:
                os.remove(stale_path)
            except OSError:
                pass

