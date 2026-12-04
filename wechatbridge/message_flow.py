"""Inbound message-processing pipeline (L5, Commit 4).

Holds the single-message and batch body functions extracted from ``main`` so
``main`` stays under the 1100-line budget, with the ref/part extraction helpers.
Every cross-cutting dependency is a ``mock.patch.object(main, ...)`` target in
the legacy suite; each public entry point calls ``_sync_from_main()`` which
copies the *live* attribute values from ``wechatbridge.main`` into this module's
globals immediately before use (runtime sys.modules access only — no import cycle).
The serial-entry invariants and ``_active_run.in_reply_phase`` remain in ``main``.
"""

from __future__ import annotations

import sys
import asyncio
import os
import time
import uuid
import logging
from io import StringIO

from .ilink import ILinkClient, SendResult, send_succeeded
from .formatting import format_error, format_info, format_notice
from .inbound_media import prepare_media_validation
from .config import config
from .runner_common import get_session_dir, load_prefs, validate_add_dir, MAX_ADD_DIRS
from .security import _sanitize_prompt_at_paths
from .update_check import maybe_notify_admin
from .outbox import flush_pending_replies, remember_context_token, send_media_to_user, send_to_user
from .result import RunResult
from . import __version__  # noqa: F401

logger = logging.getLogger("wechatbridge")

_REF_TEXT_MAX = 1200
_BATCH_MEDIA_DOWNLOAD_CONCURRENCY = 3

_SYNC_NAMES = ['ILinkClient', 'MAX_ADD_DIRS', 'RunResult', '_BATCH_MEDIA_DOWNLOAD_CONCURRENCY', '_HANDLED', '_REF_TEXT_MAX', '_active_run', '_current_record', '_detect_image_ext', '_handle_slash', '_run_llm_with_guard', '_sanitize_display_filename', '_sanitize_prompt_at_paths', '_write_inbound_bytes', 'asyncio', 'config', 'flush_pending_replies', 'format_error', 'format_info', 'format_notice', 'gate_and_run', 'get_session_dir', 'load_prefs', 'logger', 'maybe_notify_admin', 'os', 'prepare_media_validation', 'remember_context_token', 'send_artifacts_back', 'send_succeeded', 'send_to_user', 'time', 'uuid', 'validate_add_dir', 'current_turn', 'TurnRecord', 'MediaItem', 'format_error_card']


def _sync_from_main() -> None:
    """Copy live values of patchable symbols from ``main`` into our globals."""
    mod = sys.modules.get("wechatbridge.main")
    if mod is None:
        return
    g = globals()
    for name in _SYNC_NAMES:
        if hasattr(mod, name):
            g[name] = getattr(mod, name)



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
        title = ref.get("title")
        body = title if isinstance(title, str) else ""
    body = body.strip()
    if not body:
        return ""

    # @path injection defence: sanitise against the session/extra roots.
    try:
        body = _sanitize_prompt_at_paths(body, get_session_dir())
    except Exception:
        logger.debug("引用消息清洗失败，按原文截断处理", exc_info=True)
    if len(body) > _REF_TEXT_MAX:
        body = body[:_REF_TEXT_MAX] + "…"
    return body



def _format_ref_prompt(ref_text: str, user_text: str) -> str:
    """Prepend the quoted-message block to the user prompt."""
    return f"[引用消息]\n{ref_text}\n\n{user_text}"



def _extract_msg_parts(msg: dict) -> tuple:
    """Extract (text, image_media, file_media, file_name, voice_text, has_voice, unsupported_types, media_count, image_count, ref_text)."""
    raw_items = msg.get("item_list") if isinstance(msg, dict) else []
    item_list = raw_items if isinstance(raw_items, list) else []
    ref_text = _extract_ref_text(msg)
    text = ""
    image_media = None
    file_media = None
    file_name = ""
    voice_text = ""
    has_voice = False
    unsupported_types: list = []
    media_count = 0
    image_count = 0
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
            if image_media is None:
                raw_ii = item.get("image_item")
                image_item = raw_ii if isinstance(raw_ii, dict) else {}
                raw_media = image_item.get("media")
                media = raw_media if isinstance(raw_media, dict) else {}
                if media.get("encrypt_query_param") or media.get("full_url"):
                    image_media = media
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
            if file_media is None:
                raw_fi = item.get("file_item")
                fi = raw_fi if isinstance(raw_fi, dict) else {}
                raw_media = fi.get("media")
                media = raw_media if isinstance(raw_media, dict) else {}
                if media.get("encrypt_query_param") or media.get("full_url"):
                    file_media = media
                    raw_fn = fi.get("file_name")
                    file_name = raw_fn if isinstance(raw_fn, str) else ""
        elif item_type not in (1, 2, 3, 4):
            unsupported_types.append(item_type)
    return text, image_media, file_media, file_name, voice_text, has_voice, unsupported_types, media_count, image_count, ref_text



async def _process_message_impl(client: ILinkClient, msg: dict) -> None:
    """Message body of process_message (runs under the progress watcher).

    Same contract as before: early returns are fine — the caller's finally
    cancels the progress watcher on every path.
    """
    _sync_from_main()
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
            await send_to_user(
                client,
                format_error("工作区异常", "工作区标记异常，请检查工作区 `.workspace` 标记后重试。"),
                context_token=context_token,
                to_user=from_user,
                queue_on_failure=False,
            )



async def _process_batch_body(
    client: ILinkClient,
    batch_msgs: list,
    *,
    split_notice: str = "",
) -> None:
    """Process a coalesced batch of normal messages (single-user BOT)."""
    _sync_from_main()
    if not batch_msgs:
        return
    latest_msg = batch_msgs[-1]
    from_user = latest_msg.get("from_user_id", "")
    context_token = latest_msg.get("context_token", "")
    if not context_token:
        return

    remember_context_token(context_token, from_user)
    await flush_pending_replies(client, context_token=context_token)
    await maybe_notify_admin(
        lambda t: send_to_user(client, t, context_token=context_token, to_user=from_user),
        from_user,
    )

    if split_notice:
        await send_to_user(
            client,
            split_notice,
            context_token=context_token,
            to_user=from_user,
        )

    if len(batch_msgs) == 1:
        await _process_message_body(client, batch_msgs[0])
        return

    session_dir = get_session_dir()
    extra_roots = [
        r for d in (load_prefs().get("add_dirs") or [])[:MAX_ADD_DIRS]
        for ok_d, r in [validate_add_dir(d)] if ok_d and r
    ]

    parts: list[str] = []
    errors: list[str] = []
    has_text = False
    image_count = 0
    file_count = 0
    has_multi_media = False

    # ---- Phase A: 顺序预解析 + token 推进（零并发） ----------------------------
    # 下载协程绝不触碰全局状态；remember_context_token 仍按消息原序单线程推进，
    # 与串行版 100% 一致（红线 2）。
    prepared: list[dict] = []
    for m in batch_msgs:
        m_ctx = m.get("context_token", "")
        if m_ctx:
            remember_context_token(m_ctx, from_user)
        text, image_media, file_media, file_name, voice_text, has_voice, _, media_count, _ic, ref_text = _extract_msg_parts(m)
        if media_count > 1:
            has_multi_media = True
            logger.info("批量多附件消息 from=%s count=%d", from_user, media_count)
        prepared.append({
            "text": text, "image": image_media, "file": file_media,
            "file_name": file_name, "voice": voice_text,
            "has_voice": has_voice, "kind": None, "result": None,
            "ref": ref_text,
        })

    # ---- Phase B: Semaphore(3) 有界并发下载 + 落盘即释内存 + 取消排空 ---------
    async def _download_and_save_one(kind, media, file_name):
        async with sem:
            plain_bytes = await client.download_and_decrypt_media(media)
            try:
                if kind == "image":
                    ext = _detect_image_ext(plain_bytes)
                    images_dir = os.path.join(session_dir, "images")
                    os.makedirs(images_dir, exist_ok=True)
                    try:
                        os.chmod(images_dir, 0o700)
                    except OSError:
                        pass
                    save_path = os.path.join(images_dir, f"{uuid.uuid4().hex[:12]}.{ext}")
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
                # 落盘放到工作线程，避免阻塞事件循环；落盘后立即释放解密缓冲引用。
                await asyncio.to_thread(_write_inbound_bytes, save_path, plain_bytes)
                return (save_path, len(plain_bytes), ext)
            finally:
                plain_bytes = None  # 尽早释放，最多 3 份解密缓冲驻留

    media_indices = [
        i for i, p in enumerate(prepared)
        if (p["image"] and p["image"].get("aes_key"))
        or (not p["image"] and p["file"] and p["file"].get("aes_key"))
    ]
    sem = asyncio.Semaphore(_BATCH_MEDIA_DOWNLOAD_CONCURRENCY)
    tasks: dict = {}
    if len(media_indices) >= 2:
        # 2+ 媒体才创建并发 Task；单媒体/纯文本批次直接走下方同步单路径，零额外开销。
        for i in media_indices:
            p = prepared[i]
            if p["image"]:
                p["kind"] = "image"
                media = p["image"]
            else:
                p["kind"] = "file"
                media = p["file"]
            tasks[i] = asyncio.create_task(
                _download_and_save_one(p["kind"], media, p["file_name"])
            )
        try:
            # return_exceptions=True:单个下载失败作为结果保留,交给 Phase C 按原
            # 分支记 logger.exception 并生成中文错误,不中断整批其余消息。
            outcomes = await asyncio.gather(*tasks.values(), return_exceptions=True)
        except BaseException:
            # /stop、打断合并或 relogin 排空取消时：取消并 await 全部在途 async
            # HTTP 下载任务后才退出，绝不在 client.close() 后残留悬挂流。
            # 注：取消排空的是 async HTTP 下载任务；已启动的落盘 to_thread
            # 线程不持有 HTTP 流、不受 cancel 影响，会自行结束，不阻塞取消。
            for t in tasks.values():
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks.values(), return_exceptions=True)
            raise
        for i, outcome in zip(tasks.keys(), outcomes):
            prepared[i]["result"] = outcome
    elif len(media_indices) == 1:
        # 单媒体：无并发，直接 await（结果与并发路径同构，供 Phase C 统一消费）。
        i = media_indices[0]
        p = prepared[i]
        p["kind"] = "image" if p["image"] else "file"
        media = p["image"] if p["image"] else p["file"]
        try:
            prepared[i]["result"] = await _download_and_save_one(
                p["kind"], media, p["file_name"]
            )
        except Exception as e:
            # 存异常对象本身，Phase C 按原逻辑记录 logger.exception 并判 "过大"。
            prepared[i]["result"] = e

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
            user_text = _sanitize_prompt_at_paths(user_text, session_dir, extra_roots=extra_roots)
        if ref_text:
            composed = _format_ref_prompt(ref_text, user_text) if user_text else f"[引用消息]\n{ref_text}"
        else:
            composed = user_text
        if image_media:
            if not image_media.get("aes_key"):
                logger.warning("批量图片缺少 aes_key from=%s", from_user)
                errors.append("部分图片信息不完整，请重新发送。")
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
                save_path, nbytes, ext = res
                logger.info("批量图片已保存 %s (%d bytes, ext=%s)", save_path, nbytes, ext)
                image_count += 1
                if composed:
                    parts.append(composed)
                    has_text = True
                parts.append(f"@{save_path}")
            except Exception as e:
                logger.exception("批量图片下载/解密失败: %s", e)
                if isinstance(e, ValueError) and "过大" in str(e):
                    errors.append("部分图片太大，发不进来。")
                else:
                    errors.append("部分图片没处理好，请重新发。")
        elif file_media:
            if not file_media.get("aes_key"):
                logger.warning("批量文件缺少 aes_key from=%s", from_user)
                errors.append("部分文件信息不完整，请重新发送。")
                continue
            try:
                res = p["result"]
                if isinstance(res, BaseException):
                    raise res
                save_path, nbytes, ext = res
                logger.info("批量文件已保存 %s (%d bytes)", save_path, nbytes)
                file_count += 1
                if composed:
                    parts.append(composed)
                    has_text = True
                safe_orig_name = _sanitize_display_filename(file_name)
                if safe_orig_name:
                    parts.append(f"[附件（原文件名：{safe_orig_name}）: @{save_path}]")
                else:
                    parts.append(f"@{save_path}")
            except Exception as e:
                logger.exception("批量文件下载/解密失败: %s", e)
                if isinstance(e, ValueError) and "过大" in str(e):
                    errors.append("部分文件太大，发不进来。")
                else:
                    errors.append("部分文件没处理好，请重新发。")
        elif has_voice:
            if voice_text.strip():
                vtext = voice_text.strip()
                parts.append(_format_ref_prompt(ref_text, vtext) if ref_text else vtext)
                has_text = True
        elif composed or (text.strip() or ref_text):
            if composed:
                parts.append(composed)
                has_text = True

    if not parts:
        if _active_run is not None:
            _active_run.in_reply_phase = True
        await send_to_user(
            client,
            format_error("消息处理失败", errors[0] if errors else "未能解析出有效内容，请重新发送。"),
            context_token=context_token,
            to_user=from_user,
        )
        return

    if not has_text and image_count > 0 and file_count == 0:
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
    result = await gate_and_run(client, from_user, context_token, prompt)
    if result is None:
        return
    reply, artifacts = result
    multi_media_notice = (
        "单次消息仅处理首个附件，其余附件已忽略，请分条发送。\n\n"
        if has_multi_media
        else ""
    )
    err_prefix = ("注意：" + "；".join(errors) + "\n\n") if errors else ""
    if _active_run is not None:
        _active_run.in_reply_phase = True
    send_res = await send_to_user(
        client,
        multi_media_notice + err_prefix + reply,
        context_token=context_token,
        to_user=from_user,
    )
    if send_succeeded(send_res):
        logger.info("回复已发送到 %s", from_user)
    else:
        logger.warning("回复发送失败到 %s（已入待发队列）", from_user)
    await send_artifacts_back(client, from_user, context_token, artifacts)



async def _process_message_body_inner(client: ILinkClient, msg: dict) -> None:
    """Inner implementation of _process_message_impl."""
    _sync_from_main()
    global pending_confirm

    from_user = msg.get("from_user_id", "")
    context_token = msg.get("context_token", "")

    text, image_media, file_media, file_name, voice_text, has_voice, unsupported_types, media_count, _ic, ref_text = _extract_msg_parts(msg)

    # Seam 3: enrich the current turn record with structured fields.  The
    # prompt (user_text) is filled in later once media/ref composition happens.
    rec = _current_record()
    if rec is not None:
        rec.raw_user_text = text
        rec.user_text = text
        if text.strip().startswith("/"):
            rec.is_control_cmd = True

    if not context_token:
        logger.warning(
            "Message from %s has no context_token, cannot reply", from_user
        )
        return

    # ---- Admin notification (update available, etc.) ----
    # Token tracking + outbox flush: single-user BOT, so this message's
    # context_token is the freshest address we have.
    remember_context_token(context_token, from_user)
    await flush_pending_replies(client, context_token=context_token)
    await maybe_notify_admin(
        lambda text: send_to_user(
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
    pending = pending_confirm
    if pending:
        expired = time.time() >= pending.expire_at
        if not expired and reply_text.lower() == config.confirm_token.lower():
            # User confirmed → run pending prompt, send reply, return
            logger.info("[AUDIT] user=%s confirmed dangerous prompt", from_user)
            # 先清再执行：执行异常也不能让陈旧 pending 被后续消息误触发
            pending_confirm = None
            if image_media or file_media:
                logger.info("确认回复携带媒体，媒体部分被忽略 from=%s", from_user)
            reply, artifacts = await _run_llm_with_guard(
                client, from_user, context_token, pending.prompt,
            )
            # Send reply
            result = await send_to_user(
                client, reply, context_token=context_token, to_user=from_user
            )
            if send_succeeded(result):
                logger.info("回复已发送到 %s", from_user)
            else:
                logger.warning("回复发送失败到 %s", from_user)
            # Send artifacts
            await send_artifacts_back(client, from_user, context_token, artifacts)
            return
        pending_confirm = None
        if expired:
            # Expired: don't reply, continue normal flow
            logger.info("[AUDIT] user=%s pending expired, continue normal flow", from_user)
        elif image_media or file_media:
            # 用户发来新媒体内容：取消待确认并继续处理本条消息（不静默丢弃）
            logger.info("[AUDIT] user=%s cancelled pending by sending new media", from_user)
            cancelled_notice = "已取消待确认的危险操作。\n\n"
        else:
            # User explicitly cancelled: reply cancelled, return
            logger.info("[AUDIT] user=%s cancelled dangerous prompt", from_user)
            await send_to_user(
                client,
                format_info("已取消"),
                context_token=context_token,
                to_user=from_user,
            )
            return

    # ---- Case 1: Message contains an image ----
    artifacts = []
    reply = ""
    if image_media:
        # F10: use PreparedTurn as the discriminator — an invalid media item
        # yields a PreparedTurn with prompt=None, so gate_and_run is NEVER called.
        prepared = prepare_media_validation("image", image_media)
        if prepared is not None:
            reply = prepared.error_card or ""
            logger.warning("图片缺少 aes_key from=%s", from_user)
        else:
            try:
                # Download CDN image and AES decrypt → plaintext bytes
                plain_bytes = await client.download_and_decrypt_media(image_media)

                # Detect extension from magic bytes
                ext = _detect_image_ext(plain_bytes)

                # Save to per-user session images directory
                session_dir = get_session_dir()
                images_dir = os.path.join(session_dir, "images")
                os.makedirs(images_dir, exist_ok=True)
                try:
                    os.chmod(images_dir, 0o700)
                except OSError:
                    pass
                save_path = os.path.join(images_dir, f"{uuid.uuid4().hex[:12]}.{ext}")
                with open(save_path, "wb") as f:
                    f.write(plain_bytes)

                logger.info(
                    "图片已保存 %s (%d bytes, ext=%s)",
                    save_path, len(plain_bytes), ext,
                )

                # Build prompt: user's caption if present, else default
                raw_caption = text.strip()
                extra_roots = [
                    r for d in (load_prefs().get("add_dirs") or [])[:MAX_ADD_DIRS]
                    for ok_d, r in [validate_add_dir(d)] if ok_d and r
                ]
                prompt = (
                    _sanitize_prompt_at_paths(raw_caption, session_dir, extra_roots=extra_roots)
                    if raw_caption
                    else "请描述这张图片的内容"
                )
                if ref_text:
                    prompt = _format_ref_prompt(ref_text, prompt)
                logger.info("识图 from=%s: %s @%s", from_user, prompt, save_path)
                result = await gate_and_run(client, from_user, context_token, f"{prompt} @{save_path}")
                if result is None:
                    return
                reply, artifacts = result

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
    elif file_media:
        # F10: discriminator — missing aes_key => error card, no gate_and_run.
        prepared = prepare_media_validation("file", file_media)
        if prepared is not None:
            reply = prepared.error_card or ""
            logger.warning("文件缺少 aes_key from=%s", from_user)
        else:
            try:
                plain_bytes = await client.download_and_decrypt_media(file_media)

                # Save to per-user session files directory
                session_dir = get_session_dir()
                files_dir = os.path.join(session_dir, "files")
                os.makedirs(files_dir, exist_ok=True)
                try:
                    os.chmod(files_dir, 0o700)
                except OSError:
                    pass
                # Preserve original extension from file_name (basename only)
                ext = os.path.splitext(os.path.basename(file_name or ""))[1]
                save_name = f"{uuid.uuid4().hex[:12]}{ext}" if ext else uuid.uuid4().hex[:12]
                save_path = os.path.join(files_dir, save_name)
                with open(save_path, "wb") as f:
                    f.write(plain_bytes)

                logger.info(
                    "文件已保存 %s (%d bytes)", save_path, len(plain_bytes),
                )

                raw_caption = text.strip()
                extra_roots = [
                    r for d in (load_prefs().get("add_dirs") or [])[:MAX_ADD_DIRS]
                    for ok_d, r in [validate_add_dir(d)] if ok_d and r
                ]
                prompt = (
                    _sanitize_prompt_at_paths(raw_caption, session_dir, extra_roots=extra_roots)
                    if raw_caption
                    else "请分析这个文件"
                )
                if ref_text:
                    prompt = _format_ref_prompt(ref_text, prompt)
                safe_orig_name = _sanitize_display_filename(file_name)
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
                logger.info("文件分析 from=%s: %s @%s", from_user, prompt, save_path)
                result = await gate_and_run(client, from_user, context_token, full_prompt)
                if result is None:
                    return
                reply, artifacts = result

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

    # ---- Case 1.6: Voice message (text transcription passthrough) ----
    elif has_voice:
        if voice_text.strip():
            logger.info("语音转文字 from=%s: %.100s", from_user, voice_text.strip())
            vtext = voice_text.strip()
            if ref_text:
                vtext = _format_ref_prompt(ref_text, vtext)
            result = await gate_and_run(client, from_user, context_token, vtext)
            if result is None:
                return
            reply, artifacts = result
        else:
            # WeChat failed to transcribe the voice → ask user to type.
            reply = format_error("没听清语音", "请改成打字发。")
            logger.info("语音未识别出文字 from=%s", from_user)

    # ---- Case 2: Text-only message (original logic) ----
    else:
        if not text and not ref_text:
            # 不支持的消息类型（视频 type=5、表情包、卡片等）：item_list 非空
            # 但没有可处理的文字/图片/语音/文件时给用户一条提示；
            # 空 item_list 仍静默 return。
            if unsupported_types and not has_voice:
                logger.info(
                    "不支持的消息类型 from=%s types=%s", from_user, unsupported_types
                )
                await send_to_user(
                    client,
                    (
                        format_notice('暂不支持该消息类型', '目前支持发送文字、图片、语音（需开启微信语音转文字）和文档文件，暂不支持视频、表情包或卡片消息。')
                    ),
                    context_token=context_token,
                    to_user=from_user,
                )
            else:
                logger.debug("Skipping non-text message from %s", from_user)
            return

        logger.info("收到消息 from=%s: %.100s", from_user, text)

        # Slash command interception
        if text.startswith("/"):
            logger.info("Slash command from=%s: %.200s", from_user, text)
            handled = await _handle_slash(
                client,
                text,
                context_token,
                stopped=bool(msg.get("_stopped_active_run")),
                stopped_queued=int(msg.get("_stopped_queued_count") or 0),
            )
            if handled is _HANDLED:
                return
            if handled is None:
                # D class: passthrough — run CLI normally
                result = await gate_and_run(client, from_user, context_token, prompt_text)
                if result is None:
                    return
                reply, artifacts = result
            elif isinstance(handled, (tuple, RunResult)):
                # /agent 等元指令经确认门后的执行结果
                reply, artifacts = handled
            else:
                reply = handled
        else:
            result = await gate_and_run(client, from_user, context_token, prompt_text)
            if result is None:
                return
            reply, artifacts = result

    # ---- Send reply via iLink ----
    # 多附件提示：单条消息只处理首个媒体项，其余忽略。
    multi_media_notice = ""
    if media_count > 1:
        multi_media_notice = (
            "单次消息仅处理首个附件，其余附件已忽略，请分条发送。\n\n"
        )
        logger.info("多附件消息 from=%s count=%d", from_user, media_count)

    if _active_run is not None:
        _active_run.in_reply_phase = True
    result = await send_to_user(
        client,
        cancelled_notice + multi_media_notice + reply,
        context_token=context_token,
        to_user=from_user,
    )

    if send_succeeded(result):
        logger.info("回复已发送到 %s", from_user)
    else:
        logger.warning("回复发送失败到 %s（已入待发队列）", from_user)

    # ---- Send artifacts back to WeChat ----
    await send_artifacts_back(client, from_user, context_token, artifacts)



async def _process_message_body(client, msg):
    """Wrapper: sync pending_confirm from main, run, then write it back."""
    _sync_from_main()
    mod = sys.modules.get("wechatbridge.main")
    if mod is not None:
        globals()["pending_confirm"] = getattr(mod, "pending_confirm", None)
        globals()["_pending_target"] = mod
    try:
        # call the implementation via a distinct name
        return await _process_message_body_inner(client, msg)
    finally:
        mod = globals().get("_pending_target")
        if mod is not None:
            setattr(mod, "pending_confirm", globals().get("pending_confirm"))


async def login_flow(client: ILinkClient) -> bool:
    """Perform QR code login flow.  Returns True on success."""
    _sync_from_main()
    qrcode_str, qrcode_url = await client.get_qrcode()

    # Save QR code PNG from URL
    if qrcode_url:
        try:
            import qrcode as qrcode_lib_png

            qr = qrcode_lib_png.QRCode(border=2)
            qr.add_data(qrcode_url)
            qr.make(fit=True)
            im = qr.make_image()
            parent = os.path.dirname(os.path.abspath(config.qrcode_png_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            im.save(config.qrcode_png_path)
            try:
                os.chmod(config.qrcode_png_path, 0o600)
            except OSError:
                pass
            logger.info(
                "二维码图片已保存到 %s", config.qrcode_png_path
            )
        except Exception as e:
            logger.warning("保存二维码 PNG 失败: %s", e)

        # Write URL to file for external access (restrict permissions)
        try:
            parent = os.path.dirname(os.path.abspath(config.qrcode_url_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(config.qrcode_url_path, "w") as f:
                f.write(qrcode_url)
            os.chmod(config.qrcode_url_path, 0o600)
        except Exception as e:
            logger.warning("写入二维码 URL 文件失败: %s", e)

    logger.info(
        "请用手机微信扫描 %s 或下方二维码完成绑定",
        config.qrcode_png_path,
    )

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

    logger.info("等待扫码...（超时 %d 秒）", config.qrcode_poll_timeout)

    try:
        bot_token, baseurl = await client.poll_qrcode_status(
            qrcode_str,
            timeout=config.qrcode_poll_timeout,
        )
        client.state.bot_token = bot_token
        client.state.baseurl = baseurl
        client.state.bound_at = int(time.time())
        client.state.save()
        logger.info("绑定成功！bot_token 已持久化")
        # 登录成功后清理二维码临时文件，避免遗留可复用的登录 URL / 图片
        for stale_path in (config.qrcode_png_path, config.qrcode_url_path):
            try:
                os.remove(stale_path)
            except OSError:
                pass
        return True
    except TimeoutError:
        logger.error("扫码超时，退出")
        return False

