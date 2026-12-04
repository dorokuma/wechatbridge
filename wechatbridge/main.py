"""
wechatbridge Main Entry Point.
Active iLink client that receives WeChat messages and responds via CLI backends.
Architecture: WeChat ClawBot(iLink) <-> wechatbridge(Python) <-> agy/grok/codex CLIs
"""

import argparse
import asyncio
import base64
import json
import logging
import os
import stat
import sys
import time
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass
from io import StringIO

from . import __version__
from .config import config, ensure_runtime_dirs
from .ilink import SendResult, ILinkClient, send_succeeded
from .runner_common import (
    KNOWN_BACKENDS,
    MAX_ADD_DIRS,
    QUOTA_TITLES,
    _live_key_in_path_names,
    _redact_live_key,
    _sanitize_prompt_at_paths,
    clean_session_media,
    clear_initialized,
    classify_upstream_failure,
    format_artifact_send_failure_notice,
    format_error,
    format_info,
    format_model_label,
    format_notice,
    format_ok,
    format_oversized_artifact_notice,
    format_upstream_retry_notice,
    format_warn,
    get_session_dir,
    is_dangerous,
    is_sensitive_artifact_path,
    is_upstream_throttle_reply,
    load_prefs,
    path_is_under,
    save_prefs,
    split_message_chunks,
    switch_backend_prefs,
    validate_add_dir,
)
from .update_check import update_check_loop, maybe_notify_admin, format_update_hint

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=getattr(logging, config.log_level.upper(), logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("wechatbridge")
logging.getLogger("httpx").setLevel(logging.WARNING)

# Pending dangerous-prompt confirmation — the bridge serves exactly one WeChat
# user, so this is a single slot rather than a per-user dict.
@dataclass
class PendingConfirm:
    prompt: str
    expire_at: float


pending_confirm: PendingConfirm | None = None


# Slash 处理器内部信号：该指令已完整处理（如 /agent 进入确认流程），调用方直接 return
_HANDLED = object()

# 重登录/关闭前等待在途消息任务的最长时间
_DRAIN_TIMEOUT_S = 90.0

# 后台任务强引用集合（事件循环只持弱引用，防止任务被 GC 提前回收）
_background_tasks: set = set()

# 当前 client generation 内由 _fire_interrupt_merge_notice 创建的发送任务。
# 与 msg_tasks 一并在 main_loop 的 finally 中排空/取消后再关闭 client，避免
# 轻提示在 client 已关闭后才重试。
_active_msg_tasks: set = set()

# 每轮回传给用户的产物上限：超出只发前 N 个并合并提示（防单轮刷屏/滥用）。
MAX_OUTBOUND_ARTIFACTS_PER_TURN = 10

# 单次批量合并中并发预取媒体的上限:把同时驻留的解密媒体缓冲限制在 3 份。
_BATCH_MEDIA_DOWNLOAD_CONCURRENCY = 3


# Invisible / direction-overriding chars plus every "@"-equivalent stripped
# from display filenames: zero-width U+200B–U+200F, bidi controls
# U+202A–U+202E / U+2066–U+2069 / U+061C ALM, BOM U+FEFF, fullwidth ＠ U+FF20
# (visual deception only — the on-disk name uses uuid+ext).
_DISPLAY_FILENAME_STRIP_CHARS = frozenset(
    "@＠\ufeff\u061c"
    + "".join(chr(c) for c in range(0x200B, 0x2010))
    + "".join(chr(c) for c in range(0x202A, 0x202F))
    + "".join(chr(c) for c in range(0x2066, 0x206A))
)


def _sanitize_display_filename(raw_name: str) -> str:
    """Strip control characters / newlines / '@' equivalents from a
    user-supplied filename for safe inclusion in a prompt, capped at 80
    chars. Contract: remove EVERY '@'-equivalent and every invisible /
    direction-altering character (see _DISPLAY_FILENAME_STRIP_CHARS)."""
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


def _spawn_bg(coro) -> asyncio.Task:
    """create_task + 强引用跟踪，任务结束自动移除。"""
    t = asyncio.create_task(coro)
    _background_tasks.add(t)
    t.add_done_callback(_background_tasks.discard)
    return t


# 已见消息 ID（LRU，上限 1000）——服务端重投/重启重放时跳过重复处理
_seen_msg_ids: "OrderedDict[str, None]" = OrderedDict()
_SEEN_MSG_IDS_CAP = 1000


# 去重键字段优先级，对齐官方 WeixinMessage schema（Tencent/openclaw-weixin types.ts）：
#   message_id(数值) > client_id > item_list[0].msg_id > seq
def _msg_dedup_key(msg: dict) -> str | None:
    """从入站消息提取去重键；服务端不下发任何 id 字段时返回 None（无法安全去重）。"""
    for field in ("message_id", "client_id"):
        v = msg.get(field)
        if v:
            return f"{field}:{v}"
    items = msg.get("item_list")
    if isinstance(items, list) and items and isinstance(items[0], dict):
        v = items[0].get("msg_id")
        if v:
            return f"item_msg_id:{v}"
    v = msg.get("seq")
    if v:
        return f"seq:{v}"
    return None


_dedup_field_announced = False


def _is_duplicate_msg(msg: dict) -> bool:
    global _dedup_field_announced
    key = _msg_dedup_key(msg)
    if not _dedup_field_announced:
        _dedup_field_announced = True
        if key:
            logger.info("消息去重已启用，使用字段: %s", key.split(":", 1)[0])
        else:
            logger.info("服务端未下发消息 id 字段，去重停用（依赖服务端游标）")
    if key is None:
        return False
    if key in _seen_msg_ids:
        return True
    _seen_msg_ids[key] = None
    _seen_msg_ids.move_to_end(key)
    while len(_seen_msg_ids) > _SEEN_MSG_IDS_CAP:
        _seen_msg_ids.popitem(last=False)
    return False


# ---------------------------------------------------------------------------
# Backend dispatcher — routes to agy, grok, codex, dsh or pig based on the
# single-workspace preference
# ---------------------------------------------------------------------------

def _get_backend() -> str:
    """Get the active backend (from prefs, fallback to global config)."""
    prefs = load_prefs()
    return prefs.get("backend", config.backend)


async def _run_llm(prompt: str) -> tuple[str, list]:
    """Dispatch prompt to the active backend's run function."""
    backend = _get_backend()
    try:
        if backend == "grok":
            from .grok import run_grok
            return await run_grok(prompt)
        elif backend == "codex":
            from .codex import run_codex
            return await run_codex(prompt)
        elif backend == "dsh":
            from .dsh import run_dsh
            return await run_dsh(prompt)
        elif backend == "pig":
            from .pig import run_pig
            return await run_pig(prompt)
        else:
            from .agy import run_agy
            return await run_agy(prompt)
    except (ImportError, ModuleNotFoundError) as e:
        return format_error("缺少依赖", str(e)), []


# ---------------------------------------------------------------------------
# Single-user reply plumbing
#
# The bridge serves exactly ONE WeChat user. iLink only accepts replies that
# carry a context_token handed out with an inbound message, and that token
# expires: production showed replies sent minutes later failing with
# {'ret': -2, 'errmsg': 'prepare failed'} and being dropped after 5 pointless
# retries. Two invariants protect against silent reply loss:
#   1. ``_latest_context_token`` always holds the token of the newest inbound
#      (authenticated) message; every user-facing send goes through
#      ``send_to_user`` / ``send_media_to_user`` below, which prefer it.
#   2. If iLink still rejects a send as TOKEN_INVALID and no fresher token is
#      available, the payload is appended to a durable outbox and flushed with
#      the next inbound message's token — never silently discarded.
# ---------------------------------------------------------------------------

# Newest context_token seen on any inbound message (in-process only; it is only
# ever valid while the process holds the iLink session).
_latest_context_token: str = ""

# Addressing (not multi-user design): the wxid of the most recent inbound
# message, used by sends not tied to a specific message (e.g. outbox flush).
_last_inbound_user: str = ""

# Serialises outbox mutation + send so two sends cannot interleave.
_outbox_lock = asyncio.Lock()

# One-shot "progress" notice copy (fire-and-forget; failures must never affect
# the flow). The elapsed seconds and /stop hint are filled in by the watcher.
_PROGRESS_NOTICE_TEXT = "*处理中（已用 {elapsed}s）· 发 `/stop` 可随时中止*"

# Message shown when a new message coalesces into an in-flight run that has
# already been thinking for a while (>= 5s). Runs < 5s stay fully silent.
_INTERRUPT_MERGE_NOTICE = "*已合并新消息，正在重新思考…*"
_INTERRUPT_MERGE_SILENT_S = 5.0


def remember_context_token(token: str, from_user: str = "") -> None:
    """Track the newest inbound context_token (single-user bridge)."""
    global _latest_context_token, _last_inbound_user
    if token:
        _latest_context_token = token
    if from_user:
        _last_inbound_user = from_user


def get_latest_context_token() -> str:
    return _latest_context_token


def reset_context_token() -> None:
    """Forget the tracked token (tests / process teardown)."""
    global _latest_context_token, _last_inbound_user
    _latest_context_token = ""
    _last_inbound_user = ""


# ---- Persistent outbox -----------------------------------------------------

_OUTBOX_TEXT = "text"
_OUTBOX_MEDIA = "media"


def _outbox_load() -> list:
    """Read the outbox file; unreadable/corrupt content yields an empty list.

    A corrupt outbox must not brick the bridge, but losing entries silently is
    worse than logging, so the failure is logged at WARNING.
    """
    path = config.pending_reply_path
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                logger.warning("待发队列不是常规文件（视为空）: %s", path)
                return []
            with os.fdopen(fd, "r", encoding="utf-8") as f:
                fd = -1
                data = json.load(f)
        finally:
            if fd >= 0:
                os.close(fd)
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError, json.JSONDecodeError) as e:
        logger.warning("待发队列读取失败（视为空）: %s", e)
        return []
    if not isinstance(data, list):
        logger.warning("待发队列格式异常（视为空）: %s", type(data).__name__)
        return []
    items = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        kind = entry.get("kind")
        if kind == _OUTBOX_TEXT and isinstance(entry.get("text"), str):
            items.append({"kind": _OUTBOX_TEXT, "text": entry["text"]})
        elif kind == _OUTBOX_MEDIA and isinstance(entry.get("path"), str):
            items.append({"kind": _OUTBOX_MEDIA, "path": entry["path"]})
    return items


def _outbox_save(items: list) -> None:
    """Atomically persist the outbox with 0600 perms (best effort)."""
    path = config.pending_reply_path
    tmp_path = f"{path}.tmp.{os.getpid()}"
    try:
        parent = os.path.dirname(os.path.abspath(path)) or "."
        os.makedirs(parent, exist_ok=True)
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False)
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, path)
    except OSError as e:
        logger.warning("待发队列写入失败: %s", e)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _outbox_append(item: dict) -> None:
    """Append one undeliverable payload, applying the count/size caps."""
    items = _outbox_load()
    items.append(item)
    max_items = max(1, int(getattr(config, "pending_reply_max_items", 30) or 30))
    max_bytes = max(1024, int(getattr(config, "pending_reply_max_bytes", 1024 * 1024) or 1024 * 1024))
    dropped = 0
    while len(items) > max_items:
        items.pop(0)
        dropped += 1
    while len(items) > 1 and len(json.dumps(items, ensure_ascii=False).encode("utf-8")) > max_bytes:
        items.pop(0)
        dropped += 1
    if dropped:
        logger.warning("待发队列超限，丢弃最旧的 %d 条", dropped)
    _outbox_save(items)


async def _deliver_now(client: ILinkClient, item: dict, context_token: str):
    """Attempt one outbox payload with *context_token*; return a SendResult."""
    if item.get("kind") == _OUTBOX_MEDIA:
        return await send_media_to_user(
            client, item["path"], context_token=context_token, queue_on_failure=False,
        )
    return await send_to_user(
        client, item.get("text", ""), context_token=context_token, queue_on_failure=False,
    )


async def flush_pending_replies(client: ILinkClient, context_token: str = "") -> None:
    """Try to deliver everything in the outbox with *context_token* (or the
    newest tracked one). Delivered entries leave the queue; the rest stay.

    Called right after an inbound message passes access control and before its
    body is handled, so the user sees the backlog (text prefixed with a header
    line, media in original order) ahead of the new reply.
    """
    async with _outbox_lock:
        items = _outbox_load()
        if not items:
            return
        token = context_token or _latest_context_token
        if not token:
            return
        remaining: list = []
        first_text_seen = False
        # Pre-count deliverable entries for the merge header. Text entries and
        # readable media are deliverable; media whose local file is missing or
        # unreadable is skipped below and must NOT inflate the `补发 N 条` count.
        def _media_unreadable(path: str) -> bool:
            if not path or not os.path.exists(path):
                return True
            try:
                with open(path, "rb"):
                    return False
            except OSError:
                return True

        valid_count = sum(
            1 for it in items
            if it.get("kind") != _OUTBOX_MEDIA
            or not _media_unreadable(it.get("path", ""))
        )
        if valid_count > 1:
            flush_header = f"> **补发 {valid_count} 条未送达回复**\n---\n\n"
        else:
            flush_header = "> **补发未送达回复**\n---\n\n"
        for idx, item in enumerate(items):
            if item.get("kind") == _OUTBOX_MEDIA:
                media_path = item.get("path", "")
                unreadable = _media_unreadable(media_path)
                if unreadable:
                    logger.warning("待发队列媒体文件不存在或不可读，跳过: %s", media_path)
                    await send_to_user(
                        client,
                        f"待发文件已失效，已跳过：{os.path.basename(media_path) or '未知文件'}",
                        context_token=token,
                        queue_on_failure=False,
                    )
                    continue
            payload = item
            if item.get("kind") == _OUTBOX_TEXT and not first_text_seen:
                first_text_seen = True
                payload = {"kind": _OUTBOX_TEXT, "text": flush_header + item["text"]}
            result = await _deliver_now(client, payload, token)
            if send_succeeded(result):
                logger.info("待发队列已冲刷第 %d/%d 条", idx + 1, len(items))
            else:
                # Keep this and every later entry untouched: order must not
                # change, and the token is dead for all of them anyway.
                remaining.extend(items[idx:])
                break
        _outbox_save(remaining)
        if remaining:
            logger.warning("待发队列仍有 %d 条未送达", len(remaining))


async def _send_text_chunks(
    client: ILinkClient,
    to_user: str,
    chunks: list[str],
    token: str,
):
    """Send *chunks* sequentially; return (final_result, unsent_chunks)."""
    for idx, chunk in enumerate(chunks):
        result = await client.send_message(
            to_user_id=to_user,
            text=chunk,
            context_token=token,
            baseurl=client.state.baseurl,
            bot_token=client.state.bot_token,
        )
        if not send_succeeded(result):
            return result, chunks[idx:]
    return SendResult.OK, []


async def send_to_user(
    client: ILinkClient,
    text: str,
    *,
    context_token: str = "",
    to_user: str = "",
    queue_on_failure: bool = True,
    use_latest_token: bool = True,
):
    """Send *text* to the (single) user, preferring the newest context_token.

    Behaviour:
      * Uses the tracked newest token when one is known.
      * On TOKEN_INVALID, re-reads ``_latest_context_token`` and if a newer
        token arrived while sending, retries ONCE immediately with the newest
        token (sending only undelivered chunks).
      * Still failing (on TOKEN_INVALID or FAILED) → the undelivered text is
        appended to the persistent outbox (unless ``queue_on_failure`` is False)
        so the next inbound message can flush it.

    ``use_latest_token=False`` pins the send to *context_token* and disables the
    refresh: needed for replies addressed to a sender that failed access control,
    whose token is deliberately NOT the tracked one.

    Returns the final SendResult (or FAILED when there is nothing to send).
    """
    token = context_token
    newest = _latest_context_token if use_latest_token else ""
    if newest:
        token = newest
    to_user = to_user or _default_reply_to(client)
    if not to_user or not token:
        logger.warning("无法回复用户（to_user=%s token=%s）", bool(to_user), bool(token))
        if text and queue_on_failure and token:
            async with _outbox_lock:
                _outbox_append({"kind": _OUTBOX_TEXT, "text": text})
        return SendResult.FAILED

    raw_limit = getattr(config, "message_chunk_chars", 2000)
    limit = raw_limit if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) else 2000
    chunks = split_message_chunks(text, limit)
    result, remaining = await _send_text_chunks(client, to_user, chunks, token)
    if send_succeeded(result):
        return result
    if result is SendResult.TOKEN_INVALID and use_latest_token:
        fresh = _latest_context_token
        if fresh and fresh != token:
            logger.info("context_token 已失效，用最新 token 重发一次")
            result, remaining = await _send_text_chunks(client, to_user, remaining, fresh)
            if send_succeeded(result):
                return result
    if queue_on_failure:
        unsent_text = "".join(remaining)
        if unsent_text:
            logger.warning("回复发送失败（%s），已写入待发队列", getattr(result, "name", result))
            async with _outbox_lock:
                _outbox_append({"kind": _OUTBOX_TEXT, "text": unsent_text})
    return result


async def send_media_to_user(
    client: ILinkClient,
    path: str,
    *,
    caption: str = "",
    context_token: str = "",
    to_user: str = "",
    queue_on_failure: bool = True,
):
    """Send one media file through the same token-refresh + outbox rules."""
    token = context_token
    newest = _latest_context_token
    if newest:
        token = newest
    to_user = to_user or _default_reply_to(client)
    if not to_user or not token:
        logger.warning("无法发送文件（to_user=%s token=%s）", bool(to_user), bool(token))
        if queue_on_failure and path:
            async with _outbox_lock:
                _outbox_append({"kind": _OUTBOX_MEDIA, "path": path})
        return SendResult.FAILED

    result = await client.send_media(
        to_user_id=to_user,
        baseurl=client.state.baseurl,
        bot_token=client.state.bot_token,
        context_token=token,
        path=path,
        caption=caption,
    )
    if send_succeeded(result):
        return result
    if result is SendResult.TOKEN_INVALID:
        fresh = _latest_context_token
        if fresh and fresh != token:
            logger.info("context_token 已失效，用最新 token 重发文件一次")
            result = await client.send_media(
                to_user_id=to_user,
                baseurl=client.state.baseurl,
                bot_token=client.state.bot_token,
                context_token=fresh,
                path=path,
                caption=caption,
            )
            if send_succeeded(result):
                return result
    if queue_on_failure and path:
        logger.warning("文件发送失败（%s），已写入待发队列: %s", getattr(result, "name", result), path)
        async with _outbox_lock:
            _outbox_append({"kind": _OUTBOX_MEDIA, "path": path})
    return result


def _default_reply_to(client: ILinkClient) -> str:
    """Addressing for sends not tied to a specific inbound message."""
    return getattr(client, "_reply_to_user", "") or _last_inbound_user


async def _progress_notice_watcher(
    client: ILinkClient,
    from_user: str,
    context_token: str,
    delay: float,
) -> None:
    """Send a one-shot "still working" notice if the task runs past ``delay``.

    Bound to the message's own task lifecycle: the caller cancels this watcher
    when the message finishes (success or failure), so it never outlives the
    task. Failures are swallowed to debug — a notice must never break
    processing. Sent through send_to_user with queueing disabled: a stale
    "still working" notice must not resurface minutes later.
    """
    try:
        await asyncio.sleep(delay)
        if not context_token or not from_user:
            return
        await send_to_user(
            client,
            _PROGRESS_NOTICE_TEXT.format(elapsed=int(delay)),
            context_token=context_token,
            to_user=from_user,
            queue_on_failure=False,
        )
    except asyncio.CancelledError:
        raise  # normal path: task finished before the delay
    except Exception as e:
        logger.debug("进度提示发送失败 from=%s: %s", from_user, e)


async def _run_llm_with_guard(
    client,
    from_user: str,
    context_token: str,
    prompt: str,
) -> tuple[str, list]:
    """Run the LLM with upstream throttle retry (strategy A).

    ``classify_upstream_failure`` recognises the bridge-formatted 🔔 限流 /
    额度相关 bubbles; a throttle is retried after ``config.upstream_backoff``
    up to ``config.upstream_retry_max`` (throttle) /
    ``config.upstream_quota_retry_max`` (quota) extra times. The “🔔 上游繁忙，
    正在重试” notice is sent AT MOST ONCE per turn (repeat retries stay silent
    to avoid spamming the single user).

    Pure local slash commands must not call this helper.
    """
    retry_max = max(0, int(getattr(config, "upstream_retry_max", 2) or 0))
    quota_retry_max = max(0, int(getattr(config, "upstream_quota_retry_max", 0) or 0))
    backoff = list(getattr(config, "upstream_backoff", None) or [2, 5, 12])
    if not backoff:
        backoff = [2, 5, 12]
    # Loop bound uses the larger budget; per-kind check decides early exit.
    total_attempts = max(retry_max, quota_retry_max) + 1
    reply: str = ""
    artifacts: list = []
    retry_notice_sent = False

    for attempt in range(total_attempts):
        reply, artifacts = await _run_llm(prompt)
        kind = classify_upstream_failure(reply)
        if kind is None:
            return reply, artifacts

        backend = _get_backend()
        kind_retry_max = quota_retry_max if kind == "quota" else retry_max
        # Long-term third-party / account quota is never retryable: a 30s
        # "正在重试" loop on an exhausted quota is pure waste. Force zero
        # retries regardless of a (mis)configured quota_retry_max.
        # Any bridge-formatted quota title (see QUOTA_TITLES) is never
        # retryable — cover all of them, not just a hardcoded subset, so a new
        # title cannot silently re-enable the wasteful retry loop.
        if kind == "quota" and any(
            f"**{title}**" in reply for title in QUOTA_TITLES
        ):
            kind_retry_max = 0
        logger.warning(
            "upstream_throttle user=%s attempt=%d/%d backend=%s kind=%s",
            from_user, attempt + 1, kind_retry_max + 1, backend, kind,
        )

        if attempt >= kind_retry_max:
            # No more retries for this kind — surface the formatted reply
            return reply, artifacts

        wait = float(backoff[min(attempt, len(backoff) - 1)])
        if not retry_notice_sent and context_token and from_user:
            retry_notice_sent = True
            try:
                await send_to_user(
                    client,
                    format_upstream_retry_notice(attempt + 1, kind_retry_max),
                    context_token=context_token,
                    to_user=from_user,
                )
            except Exception as e:
                logger.warning("发送上游重试提示失败: %s", e)
        logger.info(
            "upstream_retry_backoff user=%s attempt=%d/%d sleep=%.1fs backend=%s kind=%s",
            from_user, attempt + 1, kind_retry_max + 1, wait, backend, kind,
        )
        if wait > 0:
            await asyncio.sleep(wait)

    return reply, artifacts


async def _handle_slash(
    client: ILinkClient,
    text: str,
    context_token: str,
    *,
    stopped: bool = False,
    stopped_queued: int = 0,
):
    """Dispatch slash command to the active backend's handler.

    /backend 和 /agent 是元指令，在这里处理，不下发给后端。

    返回值约定：
      str      — 直接作为回复文本
      tuple    — (reply, artifacts)，经确认门后的执行结果
      None     — D 类透传，调用方应把原文交给 gate_and_run
      _HANDLED — 已完整处理（如 /agent 进入确认流程），调用方直接 return
    """
    parts = text.strip().split(maxsplit=1)
    cmd = parts[0].lower() if parts else ""
    args = parts[1] if len(parts) > 1 else ""

    # /stop — cancel running task (handled in _serial_worker / _enqueue_inbox)
    if cmd == "/stop":
        if stopped:
            return format_info("已停止当前任务")
        if stopped_queued > 0:
            return format_info(f"已取消 {stopped_queued} 条待处理消息")
        return format_info("当前没有正在执行的任务")

    # /status — at-a-glance status panel (no server absolute paths).
    if cmd == "/status":
        return _cmd_status()

    # /backend is a meta-command — switch CLI backend (single workspace)
    if cmd == "/backend":
        return _cmd_backend(args)

    # /agent 也在这里处理：统一走 gate_and_run 确认门，不能绕开 is_dangerous
    if cmd == "/agent":
        return await _cmd_agent(client, args, context_token)

    if cmd == "/version":
        return (
            format_info('版本信息', f'当前版本: `{__version__}`\n实例: `{config.instance}`  引擎: `{_get_backend()}`')
        ) + format_update_hint()

    backend = _get_backend()
    try:
        if backend == "grok":
            from .grok import handle_grok_slash_command
            return await handle_grok_slash_command(text)
        elif backend == "codex":
            from .codex import handle_codex_slash_command
            return await handle_codex_slash_command(text)
        elif backend == "dsh":
            from .dsh import handle_dsh_slash_command
            return await handle_dsh_slash_command(text)
        elif backend == "pig":
            from .pig import handle_pig_slash_command
            return await handle_pig_slash_command(text)
        else:
            from .agy import handle_slash_command
            return await handle_slash_command(text)
    except (ImportError, ModuleNotFoundError) as e:
        return format_error("缺少依赖", str(e))


def _cmd_backend(args: str) -> str:
    """Handle /backend <agy|grok|codex|dsh|pig> — switch the CLI backend.

    Switching restores that backend's remembered model/effort/mode (or empty
    project default on first visit), and resets the conversation so the new
    backend starts a fresh session.
    """
    name = args.strip().lower()
    if not name:
        prefs = load_prefs()
        current = prefs.get("backend", config.backend)
        model_label = format_model_label(prefs.get("model", ""))
        if current == "pig" and not prefs.get("model"):
            try:
                from .pig import PIG_MODEL_ID as _PIG_MODEL_ID_2
                model_label = _PIG_MODEL_ID_2
            except (ImportError, ModuleNotFoundError):
                pass
        backend_list = " / ".join(f"`{b}`" for b in KNOWN_BACKENDS)
        return (
            format_info('当前助手引擎', f'`{current}`\n模型: `{model_label}`\n\n用法: `/backend {backend_list}`')
        )
    if name not in KNOWN_BACKENDS:
        backend_list = " / ".join(f"`{b}`" for b in KNOWN_BACKENDS)
        return (
            format_error(
                "未知引擎",
                f"支持: {backend_list}\n\n" + "`/backend " + "` 或 `/backend ".join(KNOWN_BACKENDS) + "`",
            )
        )
    # 切换前先探测依赖（如 dsh 依赖 PyYAML），依赖缺失时保持原 prefs
    if name == "dsh":
        try:
            from .dsh import clear_memory, clear_session_id
        except (ImportError, ModuleNotFoundError) as e:
            return format_error("缺少依赖", str(e))
    elif name == "codex":
        try:
            from .codex import _delete_codex_thread_id
        except (ImportError, ModuleNotFoundError) as e:
            return format_error("缺少依赖", str(e))
    elif name == "pig":
        try:
            from .pig import _clear_pig_sessions as _pig_clear_sessions
            from .pig import PIG_MODEL_ID as _PIG_MODEL_ID
        except (ImportError, ModuleNotFoundError) as e:
            return format_error("缺少依赖", str(e))

    prefs = load_prefs()
    old, new = switch_backend_prefs(prefs, name)
    save_prefs(prefs)
    model_label = format_model_label(prefs.get("model", ""))
    if new == "pig" and not prefs.get("model"):
        # pig 是单模型后端：空 model 槽展示真实固定模型而非「默认（未指定）」
        model_label = _PIG_MODEL_ID
    # Reset session so new backend starts fresh (only when actually changed)
    if old != new:
        session_dir = get_session_dir()
        clear_initialized(session_dir, backend=new)
        # codex 的续聊依赖 .codex_thread_id，切换时一并清掉避免指向旧会话
        if new == "codex":
            _delete_codex_thread_id(session_dir)
        elif new == "dsh":
            clear_memory()
            clear_session_id()
        elif new == "pig":
            _pig_clear_sessions(session_dir)
        return (
            format_ok(
                "助手引擎已切换",
                f"`{old}` → `{new}` · 模型 `{model_label}`",
                inline=True,
            )
            + "\n\n对话已重置，新引擎将开始新会话。"
        )
    return (
        format_info('当前助手引擎', f'`{name}`（未变化）\n模型: `{model_label}`')
    )


def _cmd_status() -> str:
    """/status — render a compact status panel (never leak server paths).

    Only the workspace *basename* is shown; no absolute filesystem path ever
    leaves the server. Reads are best-effort so a broken prefs/workspace state
    cannot take the pure-local command down.
    """
    prefs = load_prefs()
    backend = prefs.get("backend", config.backend) or config.backend
    model = format_model_label(prefs.get("model", ""))
    if backend == "pig" and not prefs.get("model"):
        try:
            from .pig import PIG_MODEL_ID as _PID
            model = _PID
        except (ImportError, ModuleNotFoundError):
            pass
    planning = "开启" if prefs.get("mode") == "plan" else "关闭"
    try:
        add_dirs_n = len(prefs.get("add_dirs") or [])
    except (TypeError, AttributeError):
        add_dirs_n = 0
    try:
        workspace = os.path.basename(os.path.normpath(get_session_dir()))
    except (OSError, ValueError):
        workspace = "未知"
    try:
        backlog = len(_outbox_load())
    except Exception:
        backlog = 0
    detail = (
        f"- 引擎: `{backend}`\n"
        f"- 模型: `{model}`\n"
        f"- 规划模式: {planning}\n"
        f"- 额外目录: {add_dirs_n} · 工作区: `{workspace}`\n"
        f"- 待发队列: {backlog} 条\n"
        f"- 防抖: 文字 {config.batch_debounce_text_s}s / 媒体 {config.batch_debounce_media_s}s "
        f"/ 上限 {config.batch_debounce_max_s}s\n"
        f"- 打断窗口: {config.interrupt_window_s}s · 图片上限: {config.batch_max_images}\n"
        f"- 版本: `{__version__}`"
    )
    return format_info("当前状态", detail)


async def _cmd_agent(client: ILinkClient, args: str, context_token: str):
    """Handle /agent <名称> <任务> — 调用子助手执行任务。

    必须经过 gate_and_run 的危险确认门（历史上后端各自实现时绕过了该检查）。
    """
    if not config.enable_subagent:
        return format_info('该功能已禁用')
    if not args.strip():
        return format_error('缺少参数', '`/agent <名称> <任务>`')
    agent_parts = args.split(maxsplit=1)
    agent_name = agent_parts[0]
    agent_task = agent_parts[1] if len(agent_parts) > 1 else ""
    # Execution path still uses the invoke_subagent wording for the backend;
    # confirmation UI shows the user's original agent/task only.
    crafted = f"请用 invoke_subagent 调用 agent {agent_name} 执行任务：{agent_task}"
    display = (
        f"调用助手「{agent_name}」执行：{agent_task}"
        if agent_task
        else f"调用助手「{agent_name}」"
    )
    logger.info("Agent subcmd: agent=%s task=%.100s", agent_name, agent_task)
    result = await gate_and_run(
        client, _default_reply_to(client), context_token, crafted, display_prompt=display,
    )
    if result is None:
        return _HANDLED  # 已进入危险确认流程
    return result  # (reply, artifacts)


# ---------------------------------------------------------------------------
# Image file extension detection
# ---------------------------------------------------------------------------

def _detect_image_ext(data: bytes) -> str:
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


def _write_inbound_bytes(save_path: str, data: bytes) -> None:
    """Write one decrypted inbound media buffer to disk (worker-thread helper)."""
    with open(save_path, "wb") as f:
        f.write(data)


# ---------------------------------------------------------------------------
# QR code login flow
# ---------------------------------------------------------------------------
async def login_flow(client: ILinkClient) -> bool:
    """Perform QR code login flow.  Returns True on success."""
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


async def gate_and_run(
    client,
    from_user,
    context_token,
    prompt,
    *,
    display_prompt: str | None = None,
) -> tuple[str, list] | None:
    """Check prompt with is_dangerous; if dangerous, ask for confirmation.

    Returns (reply, artifacts) on safe prompt, None if confirmation asked.

    ``display_prompt`` (optional) is what the user sees in the confirm bubble;
    the stored/executed prompt remains ``prompt`` (execution path unchanged).
    """
    if is_dangerous(prompt):
        global pending_confirm
        pending_confirm = PendingConfirm(
            prompt=prompt,
            expire_at=time.time() + config.pending_confirm_ttl,
        )
        shown = display_prompt if display_prompt is not None else prompt
        await send_to_user(
            client,
            (
                format_warn('危险操作确认', f'```\n{shown}\n```\n\n- 回复 **{config.confirm_token}** → 执行\n- 回复其他 → 取消')
            ),
            context_token=context_token,
            to_user=from_user,
        )
        logger.warning("[AUDIT] dangerous prompt pending confirmation: user=%s prompt=%.200s", from_user, prompt)
        return None
    return await _run_llm_with_guard(client, from_user, context_token, prompt)


async def send_artifacts_back(client, from_user, context_token, artifacts) -> None:
    """Filter artifacts: only send back safe regular files under per-user session dir.

    For agy/codex: artifacts under session_dir (plus validated --add-dir roots).
    For grok/dsh: artifacts under session_dir (cwd where the CLI ran).
    Bridge-internal credentials, session state, persona files, and multi-hardlink
    files are always rejected even when located inside an allowed root.
    """
    session_dir = get_session_dir()
    backend = _get_backend()
    add_dirs = []
    if backend == "grok":
        # grok runs with cwd=session_dir, artifacts are under session_dir
        allowed_root = session_dir
    elif backend == "codex":
        # codex runs with cwd=session_dir; file_change paths may also land in
        # user-approved --add-dir roots, so allow those too.
        allowed_root = session_dir
    elif backend == "dsh":
        # dsh runs with cwd=session_dir (per-user workspace); artifacts are
        # files the model created there. Session transcripts live at machine-wide
        # $DSH_HOME/sessions/ (outside per-user tree) and are cleaned by cutoff,
        # so they never match anyway.
        allowed_root = session_dir
    elif backend == "pig":
        # pig runs with cwd=session_dir; tool-written files may also land in
        # user-approved /add-dir roots, so allow those too.
        allowed_root = session_dir
    else:
        # agy runs with cwd=session_dir, artifacts are under session_dir
        allowed_root = session_dir

    # codex and agy both support --add-dir; re-verify stored roots at send time.
    # Only keep roots that currently exist, are real directories, and still
    # resolve inside the configured allowed roots (session dir + config
    # add_dir_roots), capped at MAX_ADD_DIRS. Deleted dirs, plain files,
    # out-of-bounds paths and symlink escapes must not become artifact allow
    # roots. grok and dsh do not use add-dir.
    if backend in ("codex", "agy", "pig"):
        prefs = load_prefs()
        for d in (prefs.get("add_dirs", []) or [])[:MAX_ADD_DIRS]:
            ok, resolved = validate_add_dir(d)
            if ok:
                add_dirs.append(resolved)

    async def _notify_failure(name: str, reason: str) -> None:
        # Never echo server absolute paths to WeChat users; the display
        # name is additionally redacted so a live key embedded in the
        # artifact filename cannot ride the notice back (defense in depth
        # on top of format_artifact_send_failure_notice's own redaction).
        await send_to_user(
            client,
            format_artifact_send_failure_notice(_redact_live_key(name), reason),
            context_token=context_token,
            to_user=from_user,
        )

    for idx, (art_name, art_path) in enumerate(artifacts):
        # A live Magpie key embedded in the artifact file name would leak
        # inside the file_item payload (ilink sends basename verbatim) and
        # inside every user-facing notice — treat as sensitive.
        if _live_key_in_path_names(art_name):
            # The name (and resolved path) may embed a live key — never
            # log it raw, and never send it to the user unredacted.
            logger.warning(
                "Blocked artifact with live key in name: %s", _redact_live_key(art_name)
            )
            await _notify_failure(art_name, "skipped")
            continue
        if idx >= MAX_OUTBOUND_ARTIFACTS_PER_TURN:
            try:
                await send_to_user(
                    client,
                    (
                        f"🔔 本次共生成 {len(artifacts)} 个文件，"
                        f"已发送前 {MAX_OUTBOUND_ARTIFACTS_PER_TURN} 个；"
                        f"其余文件请让助手打包压缩后再发送。"
                    ),
                    context_token=context_token,
                    to_user=from_user,
                )
            except Exception as e:
                logger.warning("Failed to send artifact-cap notice: %s", e)
            break
        try:
            # realpath check blocks symlink escape outside allowed root
            if not path_is_under(art_path, allowed_root):
                ok_root = False
                for d in add_dirs:
                    if path_is_under(art_path, d):
                        ok_root = True
                        break
                if not ok_root:
                    logger.debug("skip non-allowed artifact: %s", art_path)
                    await _notify_failure(art_name, "skipped")
                    continue
            real_path = os.path.realpath(art_path)
            # Sensitive scan does disk I/O (stat + credential reads); run it in a
            # worker thread so a large artifact never blocks the long-poll loop.
            if await asyncio.to_thread(is_sensitive_artifact_path, real_path, session_dir):
                # The path itself may carry a live key in a segment — log
                # the redacted form only.
                logger.warning(
                    "Blocked sensitive/internal artifact: %s", _redact_live_key(real_path)
                )
                await _notify_failure(art_name, "skipped")
                continue
            try:
                st = os.lstat(real_path)
            except OSError:
                st = None
            if st is None or not stat.S_ISREG(st.st_mode):
                logger.warning("Artifact not found: %s", art_path)
                await _notify_failure(art_name, "not_found")
                continue
            if st.st_nlink > 1:
                logger.warning(
                    "Blocked hardlinked artifact (st_nlink=%d): %s",
                    st.st_nlink, real_path,
                )
                await _notify_failure(art_name, "skipped")
                continue
            art_path = real_path
            # Basename of the resolved path is what ilink actually sends.
            if _live_key_in_path_names(os.path.basename(art_path)):
                logger.warning(
                    "Blocked artifact with live key in basename: %s",
                    _redact_live_key(art_path),
                )
                await _notify_failure(art_name, "skipped")
                continue
            file_size = st.st_size
            if file_size == 0:
                logger.warning("Artifact is empty (0 bytes), skipping: %s", art_path)
                continue
            if file_size > config.max_outbound_file_bytes:
                size_mb = file_size / (1024 * 1024)
                # Never echo server absolute paths to WeChat users
                logger.info(
                    "Artifact too large (%.1f MB), kept on server: %s",
                    size_mb, art_path,
                )
                await send_to_user(
                    client,
                    format_oversized_artifact_notice(art_name, size_mb),
                    context_token=context_token,
                    to_user=from_user,
                )
                continue
            media_result = await send_media_to_user(
                client,
                art_path,
                context_token=context_token,
                to_user=from_user,
            )
            if send_succeeded(media_result):
                logger.info("Artifact sent: %s -> %s", art_name, from_user)
            else:
                logger.warning("Failed to send artifact: %s", art_name)
                await _notify_failure(art_name, "send_failed")
        except Exception as e:
            logger.exception("Error sending artifact %s: %s", art_name, e)
            try:
                await _notify_failure(art_name, "error")
            except Exception:
                logger.exception("Failed to notify user about artifact error: %s", art_name)


# ---------------------------------------------------------------------------
# Message processing
# ---------------------------------------------------------------------------
async def process_message(client: ILinkClient, msg: dict) -> None:
    """Process a single WeChat message.

    - Image messages (type==2 item): download, AES decrypt, detect ext, save,
      then run CLI with ``prompt @path`` for image recognition.
    - Text-only messages: original logic (slash interception + run_llm).

    Image messages bypass slash command interception; the text caption (if any)
    is used as the prompt, otherwise a default prompt is used.
    """
    from_user = msg.get("from_user_id", "")
    context_token = msg.get("context_token", "")
    raw_items = msg.get("item_list")
    item_list = raw_items if isinstance(raw_items, list) else []
    logger.debug(
        "process_message: from=%s msg_type=%d items=%d",
        from_user, msg.get("message_type", 0), len(item_list),
    )

    # Long-task progress notice: one-shot watcher bound to this message's
    # lifecycle — created before any work, cancelled in finally so no
    # background task is left behind on any return path.
    _progress_task = (
        asyncio.create_task(
            _progress_notice_watcher(
                client, from_user, context_token,
                config.progress_notice_delay,
            )
        )
        if config.progress_notice
        else None
    )
    try:
        await _process_message_impl(client, msg)
    finally:
        if _progress_task is not None:
            _progress_task.cancel()
            try:
                await _progress_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass


_REF_TEXT_MAX = 1200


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


async def _process_message_body(client: ILinkClient, msg: dict) -> None:
    """Inner implementation of _process_message_impl."""
    global pending_confirm

    from_user = msg.get("from_user_id", "")
    context_token = msg.get("context_token", "")

    text, image_media, file_media, file_name, voice_text, has_voice, unsupported_types, media_count, _ic, ref_text = _extract_msg_parts(msg)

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
        if not image_media.get("aes_key"):
            reply = format_error("图片处理失败", "图片信息不完整，请重新发。")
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
        if not file_media.get("aes_key"):
            reply = format_error("文件处理失败", "文件信息不完整，请重新发。")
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
            elif isinstance(handled, tuple):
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


# ---------------------------------------------------------------------------
# Scratch TTL cleanup
# ---------------------------------------------------------------------------

def clean_scratch():
    """Remove old global scratch files and session workspace media."""
    scratch_dir = config.agy_scratch_dir
    if os.path.isdir(scratch_dir):
        now = time.time()
        cutoff = now - config.scratch_retention_days * 86400
        try:
            for name in os.listdir(scratch_dir):
                path = os.path.join(scratch_dir, name)
                if os.path.isfile(path):
                    mtime = os.path.getmtime(path)
                    if mtime < cutoff:
                        os.remove(path)
                        logger.info(
                            "Scratch cleanup: removed %s (age %.1f days)",
                            path, (now - mtime) / 86400,
                        )
        except OSError as e:
            logger.error("Scratch cleanup error: %s", e)
    removed = clean_session_media()  # images/files + safe session temps (A+C)
    if removed:
        logger.info("Session temp cleanup: removed %d files", removed)
    # NOTE: everything here runs in a worker thread (asyncio.to_thread); only
    # filesystem state is touched, never event-loop state.


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------
async def periodic_clean_scratch():
    """Run clean_scratch every 3600 seconds as a background task."""
    while True:
        try:
            await asyncio.sleep(3600)
            # 同步文件遍历放到线程池，避免阻塞事件循环卡死长轮询心跳
            await asyncio.to_thread(clean_scratch)
        except Exception as e:
            logger.exception("periodic_clean_scratch error: %s", e)


async def main_loop() -> None:
    """Main daemon loop: manages state, QR login, and message receiving."""
    ensure_runtime_dirs()
    # 同步文件遍历放到线程池，避免阻塞事件循环
    await asyncio.to_thread(clean_scratch)
    if config.update_check_enabled:
        _spawn_bg(update_check_loop())
    _spawn_bg(periodic_clean_scratch())
    while True:
        client = ILinkClient()
        # 本轮 client 的在途消息任务（强引用持有，relogin 前排空，避免拿死连接发消息）
        msg_tasks: set = set()
        try:
            state_loaded = client.state.load()

            if not state_loaded or not client.state.bot_token:
                try:
                    success = await login_flow(client)
                except Exception as e:
                    # 网络抖动/服务端异常不应直接杀死 daemon
                    logger.exception("登录流程异常，5 秒后重试: %s", e)
                    await asyncio.sleep(5)
                    continue
                if not success:
                    logger.warning("扫码超时，3 秒后重新获取二维码等待扫码")
                    await asyncio.sleep(3)
                    continue

            baseurl = client.state.baseurl
            bot_token = client.state.bot_token
            logger.info("开始长轮询 iLink 消息 (baseurl=%s)", baseurl)

            # One serial worker per client generation: joining msg_tasks means the
            # relogin finally block drains/cancels it before client.close().
            _fail_waiters()
            worker = asyncio.create_task(_serial_worker(client))
            msg_tasks.add(worker)

            def _on_worker_done(_t, _tasks=msg_tasks, _w=worker):
                _tasks.discard(_w)
                _fail_waiters()

            worker.add_done_callback(_on_worker_done)

            # Inner loop: long-poll for messages
            get_updates_buf = ""
            fail_delay = 0.5  # 网络异常指数退避，封顶 30s
            consecutive_errors = 0
            while True:
                try:
                    msgs, new_buf = await client.get_updates(
                        get_updates_buf, baseurl, bot_token
                    )
                    fail_delay = 0.5  # 成功一次即重置退避
                    if consecutive_errors > 0:
                        logger.info(
                            "Poll loop recovered after %d consecutive error(s)",
                            consecutive_errors,
                        )
                        consecutive_errors = 0
                except Exception as e:
                    # Token invalidated (401/403) → break for re-login
                    logger.exception("长轮询异常: %s", e)
                    consecutive_errors += 1
                    if not client.state.bot_token:
                        logger.warning("Bot token 已失效，准备重新登录")
                        break
                    # Network hiccup → 指数退避后重试
                    await asyncio.sleep(fail_delay)
                    fail_delay = min(fail_delay * 2, 30.0)
                    continue

                # Always update cursor with the server-returned value
                get_updates_buf = new_buf

                for msg in msgs:
                    msg_type = msg.get("message_type", 0)
                    if msg_type == 1:  # User message
                        if _is_duplicate_msg(msg):
                            logger.info("跳过重复投递的消息: %s", _msg_dedup_key(msg))
                            continue
                        logger.debug("inbound msg keys: %s", sorted(msg.keys()))
                        # Non-blocking async task creation: enqueue into the single serial entry point
                        t = asyncio.create_task(_enqueue_and_wait(client, msg))
                        msg_tasks.add(t)
                        t.add_done_callback(msg_tasks.discard)
                    else:
                        logger.debug(
                            "跳过 message_type=%s", msg_type
                        )

                if not client.state.bot_token:
                    break

        except KeyboardInterrupt:
            logger.info("收到退出信号")
            raise
        finally:
            # 先排空/取消在途消息任务（含轻提示发送任务），再关连接，避免任务拿死 client 静默失败
            drain_set = set(msg_tasks) | set(_active_msg_tasks)
            if drain_set:
                logger.info(
                    "等待 %d 个在途消息任务完成（最长 %.0fs）...",
                    len(drain_set), _DRAIN_TIMEOUT_S,
                )
                _, still_pending = await asyncio.wait(drain_set, timeout=_DRAIN_TIMEOUT_S)
                if still_pending:
                    logger.warning("强制取消 %d 个未完成的在途任务", len(still_pending))
                    for t in still_pending:
                        t.cancel()
                    await asyncio.gather(*still_pending, return_exceptions=True)
            _active_msg_tasks.clear()
            await client.close()

        # Decide whether to re-login or exit
        if not client.state.bot_token:
            logger.info("Bot token 已失效，重新执行登录流程...")
            # Small delay before re-login to avoid tight loop
            await asyncio.sleep(2)
            continue  # outer loop → re-login
        else:
            # Normal exit (should not happen in steady-state)
            break


# ---------------------------------------------------------------------------
# Single serial entry point
#
# The bridge serves one user, so messages must be handled strictly one at a
# time. This module owns the ONE entry (`_await_inbox` + `_serialize_lock`) that
# every inbound message passes through before `process_message`; there is no
# per-user bucket, no concurrency semaphore and no "busy / queued" reply.
#
# Phase 2 (interrupt-and-merge) replaces exactly one thing here: `_await_inbox`
# becomes the interrupt controller (cancel the running task, merge the pending
# inbox, re-run). Nothing else may call `process_message` directly, so that swap
# stays localised — keep the boundary intact.
#
# main_loop keeps its own invariants untouched: msg_tasks holds strong refs and
# is drained (with timeout cancel) before client.close() on relogin.
# ---------------------------------------------------------------------------

_serialize_lock = asyncio.Lock()
# Inbox entries are (msg, waiter) pairs; the waiter is the poll-loop task's
# future. One worker drains it, so the queue is bounded by design and never
# needs pruning.
_inbox: deque = deque()
_inbox_arrived: asyncio.Event | None = None


@dataclass
class _InboundMsgInfo:
    kind: str  # "coalesceable" | "stop" | "control" | "passthrough"
    from_user: str
    is_media: bool = False
    image_count: int = 0


@dataclass
class _ActiveRunState:
    task: asyncio.Task
    from_user: str
    is_coalesceable: bool
    started_at: float
    batch_items: list
    in_reply_phase: bool = False
    interrupt_requested: bool = False
    stop_requested: bool = False


_active_run: _ActiveRunState | None = None
_last_stopped_by_user: bool = False


def _inspect_inbound_msg(msg: dict) -> _InboundMsgInfo:
    """Classify an inbound message for batching, isolation, and interrupt decisions."""
    try:
        if not isinstance(msg, dict):
            return _InboundMsgInfo(kind="passthrough", from_user="")
        raw_from = msg.get("from_user_id", "")
        from_user = raw_from if isinstance(raw_from, str) else ""
        raw_ctx = msg.get("context_token", "")
        context_token = raw_ctx if isinstance(raw_ctx, str) else ""
        if not context_token:
            return _InboundMsgInfo(kind="passthrough", from_user=from_user)

        text, image_media, file_media, _fn, _vt, has_voice, _unsup, _mc, image_count, ref_text = _extract_msg_parts(msg)
        stripped = text.strip()

        if stripped.startswith("/") and not image_media and not file_media:
            cmd = stripped.split(maxsplit=1)[0].lower()
            if cmd == "/stop":
                return _InboundMsgInfo(kind="stop", from_user=from_user)
            return _InboundMsgInfo(kind="control", from_user=from_user)

        pending = pending_confirm
        if pending is not None and time.time() < pending.expire_at:
            return _InboundMsgInfo(kind="control", from_user=from_user)

        has_content = bool(stripped or image_media or file_media or has_voice or ref_text)
        if not has_content:
            return _InboundMsgInfo(kind="passthrough", from_user=from_user)

        return _InboundMsgInfo(
            kind="coalesceable",
            from_user=from_user,
            is_media=bool(image_media or file_media),
            image_count=image_count,
        )
    except Exception as e:
        raw_from = msg.get("from_user_id", "") if isinstance(msg, dict) else ""
        from_user = raw_from if isinstance(raw_from, str) else ""
        logger.warning("入站消息分类异常，降级 passthrough (from=%s): %s", from_user, e)
        return _InboundMsgInfo(kind="passthrough", from_user=from_user)


def _resolve_waiters(waiter) -> None:
    """Resolve a single Future or a list of Futures."""
    if waiter is None:
        return
    if isinstance(waiter, list):
        for w in waiter:
            if w is not None and not w.done():
                w.set_result(None)
    elif not waiter.done():
        waiter.set_result(None)


async def _await_inbox(pre_batch: list | None = None) -> tuple:
    """Wait for the next inbox entry (or coalesce a batch of normal messages).

    Single-consumer by construction (one `_serial_worker`), so clearing the
    wake-up event only when the inbox is observed empty is enough: every
    producer append sets it again, so no message can be lost and the worker
    never busy-spins.
    """
    global _inbox_arrived

    batch: list = []
    try:
        if pre_batch:
            batch = list(pre_batch)
            last_info = _inspect_inbound_msg(batch[-1][0])
            img_count = sum(_inspect_inbound_msg(m).image_count for m, _ in batch)
            batch_user = last_info.from_user
        else:
            while not _inbox:
                if _inbox_arrived is None:
                    _inbox_arrived = asyncio.Event()
                elif _inbox_arrived.is_set():
                    _inbox_arrived.clear()
                await _inbox_arrived.wait()

            first_msg, first_waiter = _inbox.popleft()
            if not _inbox and _inbox_arrived is not None:
                _inbox_arrived.clear()
            first_info = _inspect_inbound_msg(first_msg)
            if first_info.kind != "coalesceable":
                return first_msg, first_waiter

            batch = [(first_msg, first_waiter)]
            last_info = first_info
            img_count = first_info.image_count
            batch_user = first_info.from_user

        loop = asyncio.get_running_loop()
        max_s = max(0.0, float(config.batch_debounce_max_s))
        deadline_max = loop.time() + max_s
        split_notice = ""

        while True:
            stopped_in_debounce = False
            control_boundary = False
            while _inbox:
                nxt_msg, _nxt_waiter = _inbox[0]
                nxt_info = _inspect_inbound_msg(nxt_msg)
                if nxt_info.kind == "stop":
                    stopped_in_debounce = True
                    break
                if nxt_info.kind != "coalesceable" or nxt_info.from_user != batch_user:
                    control_boundary = True
                    break
                max_imgs = max(1, int(config.batch_max_images))
                if nxt_info.image_count > 0 and img_count > 0 and (img_count + nxt_info.image_count) > max_imgs:
                    split_notice = f"单批图片已达上限（最多 {max_imgs} 张），已自动分批处理。"
                    break
                _inbox.popleft()
                batch.append((nxt_msg, _nxt_waiter))
                img_count += nxt_info.image_count
                last_info = nxt_info

            if not _inbox and _inbox_arrived is not None:
                _inbox_arrived.clear()

            if stopped_in_debounce:
                _resolve_waiters([w for _, w in batch])
                stop_msg, stop_waiter = _inbox.popleft()
                if not _inbox and _inbox_arrived is not None:
                    _inbox_arrived.clear()
                stop_msg = dict(stop_msg)
                stop_msg["_stopped_queued_count"] = len(batch)
                return stop_msg, stop_waiter

            if split_notice or control_boundary:
                break

            quiet_s = float(
                config.batch_debounce_media_s if last_info.is_media else config.batch_debounce_text_s
            )
            wait_s = min(max(0.0, quiet_s), max(0.0, deadline_max - loop.time()))
            if wait_s <= 0:
                break

            if _inbox_arrived is None:
                _inbox_arrived = asyncio.Event()
            elif _inbox_arrived.is_set() and not _inbox:
                _inbox_arrived.clear()
            try:
                await asyncio.wait_for(_inbox_arrived.wait(), timeout=wait_s)
            except asyncio.TimeoutError:
                break

        if len(batch) == 1 and not split_notice:
            return batch[0]

        batch_msgs = [m for m, _ in batch]
        waiters = [w for _, w in batch]
        latest_msg = batch_msgs[-1]
        batch_dict = {
            "from_user_id": latest_msg.get("from_user_id", ""),
            "context_token": latest_msg.get("context_token", ""),
            "_batch_msgs": batch_msgs,
            "_split_notice": split_notice,
        }
        return batch_dict, waiters
    except BaseException:
        if batch:
            _resolve_waiters([w for _, w in batch])
        raise


def _enqueue_inbox(msg: dict, waiter=None, client=None) -> None:
    """Hand *(msg, waiter)* to the serial worker (called from the poll loop).

    ``client`` is optional and only used to fire the graded interrupt notice
    (a fire-and-forget send that must never block or fail the enqueue).
    """
    global _inbox_arrived
    _inbox.append((msg, waiter))

    active = _active_run
    if active is not None and not active.task.done():
        info = _inspect_inbound_msg(msg)
        if info.kind == "stop":
            active.stop_requested = True
            active.task.cancel()
        elif (
            info.kind == "coalesceable"
            and active.is_coalesceable
            and active.from_user == info.from_user
            and not active.in_reply_phase
            and not active.stop_requested
            and config.interrupt_window_s > 0
            and (time.monotonic() - active.started_at) <= config.interrupt_window_s
        ):
            # Graded feedback: fire at most one ultra-light notice per active
            # run. `not active.interrupt_requested` is checked BEFORE setting
            # the flag so a burst of interrupt messages only notifies once.
            elapsed = time.monotonic() - active.started_at
            if (
                not active.interrupt_requested
                and elapsed >= _INTERRUPT_MERGE_SILENT_S
                and client is not None
            ):
                _fire_interrupt_merge_notice(client, msg)
            active.interrupt_requested = True
            active.task.cancel()

    if _inbox_arrived is not None:
        _inbox_arrived.set()


def _fire_interrupt_merge_notice(client, msg: dict) -> None:
    """Fire-and-forget light merge notice; never blocks or raises."""
    try:
        token = msg.get("context_token", "") or _latest_context_token
        to_user = msg.get("from_user_id", "") or _last_inbound_user
        if not token or not to_user:
            return
        task = asyncio.create_task(
            send_to_user(
                client,
                _INTERRUPT_MERGE_NOTICE,
                context_token=token,
                to_user=to_user,
                queue_on_failure=False,
            )
        )
        # Track in the current generation so main_loop drains/cancels it before
        # closing the client (no retry on an already-closed connection).
        _active_msg_tasks.add(task)
        task.add_done_callback(_active_msg_tasks.discard)
    except Exception as e:
        logger.debug("合并提示发送失败: %s", e)


def _inbox_size() -> int:
    """Pending messages (worker waiting or inside process_message)."""
    return len(_inbox)


async def _safe_process_message(client: ILinkClient, msg: dict) -> None:
    """Log-and-swallow wrapper: one message failure must never kill the worker."""
    try:
        await process_message(client, msg)
    except Exception as e:
        logger.exception("处理消息异常 (from=%s): %s", msg.get("from_user_id", ""), e)


async def _serial_worker(client: ILinkClient) -> None:
    """Drain the inbox strictly one message/batch at a time under ``_serialize_lock``.

    Started once per client generation by main_loop and cancelled together with
    the msg_tasks set on relogin, so it never outlives the client it holds.
    Every inbox message carries the poll-loop task that awaits its outcome, so
    ``msg_tasks`` draining still means "all in-flight handling is finished".
    """
    global _active_run, _last_stopped_by_user
    pre_batch: list | None = None
    batch_items: list = []
    try:
        while True:
            msg, waiter = await _await_inbox(pre_batch=pre_batch)
            pre_batch = None
            info = _inspect_inbound_msg(msg)
            is_batch = "_batch_msgs" in msg
            is_coalesceable = is_batch or (info.kind == "coalesceable")
            from_user = msg.get("from_user_id", "")
            batch_items = (
                list(zip(msg["_batch_msgs"], waiter))
                if is_batch
                else [(msg, waiter)]
            )

            if info.kind == "stop":
                stopped = _last_stopped_by_user
                _last_stopped_by_user = False
                msg = dict(msg)
                msg["_stopped_active_run"] = stopped

            async with _serialize_lock:
                task = asyncio.create_task(_safe_process_message(client, msg))
                run_state = _ActiveRunState(
                    task=task,
                    from_user=from_user,
                    is_coalesceable=is_coalesceable,
                    started_at=time.monotonic(),
                    batch_items=batch_items,
                )
                _active_run = run_state
                try:
                    await asyncio.wait({task})
                except asyncio.CancelledError:
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    _resolve_waiters([w for _, w in batch_items])
                    raise
                else:
                    if task.cancelled():
                        if run_state.stop_requested:
                            _last_stopped_by_user = True
                            _resolve_waiters([w for _, w in batch_items])
                        elif run_state.interrupt_requested:
                            pre_batch = batch_items
                        else:
                            _last_stopped_by_user = False
                            _resolve_waiters([w for _, w in batch_items])
                    else:
                        exc = task.exception()
                        if exc is not None:
                            if not isinstance(exc, Exception):
                                _resolve_waiters([w for _, w in batch_items])
                                raise exc
                            logger.exception("处理消息任务异常: %s", exc)
                        _last_stopped_by_user = False
                        _resolve_waiters([w for _, w in batch_items])
                finally:
                    _active_run = None
            batch_items = []
    finally:
        if pre_batch:
            _resolve_waiters([w for _, w in pre_batch])
        if batch_items:
            _resolve_waiters([w for _, w in batch_items])
        _active_run = None


async def _enqueue_and_wait(client: ILinkClient, msg: dict) -> None:
    """Poll-loop side: queue *msg* for the serial worker and await its outcome.

    Awaiting keeps the poll-loop task in ``msg_tasks`` alive for the whole
    handling, preserving the relogin invariant (drain in-flight work, then
    close the client). If the worker dies while we wait, ``_fail_waiters``
    releases us so the poll loop cannot hang.
    """
    waiter = asyncio.get_running_loop().create_future()
    _enqueue_inbox(msg, waiter, client=client)
    await waiter


def _fail_waiters() -> None:
    """Release every queued/being-processed waiter (worker is shutting down)."""
    global _last_stopped_by_user
    _last_stopped_by_user = False
    for _msg, waiter in list(_inbox):
        _resolve_waiters(waiter)
    _inbox.clear()
    if _inbox_arrived is not None:
        _inbox_arrived.clear()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(prog="wechatbridge", description="Bridge WeChat messages to agy, Grok Build, Codex, dsh, or pig CLIs — text/image/file/voice in, CLI replies and generated files back.")
    parser.add_argument("--version", action="version", version=f"wechatbridge {__version__}")
    parser.parse_args()
    logger.info("wechatbridge v%s 启动 (backend=%s, instance=%s)", __version__, config.backend, config.instance)
    try:
        asyncio.run(main_loop())
    except KeyboardInterrupt:
        logger.info("进程退出")
    except Exception as e:
        logger.exception("未预期错误: %s", e)
        sys.exit(1)


if __name__ == "__main__":
    main()
