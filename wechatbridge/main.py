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
import signal
import stat
import sys
import time
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass

from . import __version__
from .config import config, ensure_runtime_dirs
from .ilink import SendResult, ILinkClient, ILinkState, send_succeeded
from .security import redact_sensitive_text
from .runner_common import (
    KNOWN_BACKENDS,
    MAX_ADD_DIRS,
    _live_key_in_path_names,
    _redact_live_key,
    _sanitize_prompt_at_paths,
    clean_session_media,
    clear_initialized,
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
    load_prefs,
    path_is_under,
    save_prefs,
    split_message_chunks,
    switch_backend_prefs,
    validate_add_dir,
)
from .update_check import update_check_loop, maybe_notify_admin, format_update_hint
from .result import ErrorCategory, RunResult, RunStatus, coerce_run_result
from .media import MediaItem
from .prompting import assemble_prompt, current_record as _current_record, turn_prompt_ctx as _turn_prompt_ctx
from .postrun import (
    TurnRecord,
    current_turn,
    fire_post_run,
    shutdown_background,
    start_background_worker,
)
from .inbound_media import (
    _detect_image_ext,
    _write_inbound_bytes,
    prepare_media_validation,
    sanitize_display_filename as _sanitize_display_filename,
)
# Re-exports from Commit 4 extractions (public/test symbols keep main as their
# home so all existing mock.patch.object(main, ...) targets stay valid).
from .outbound_artifacts import (
    MAX_OUTBOUND_ARTIFACTS_PER_TURN,
    send_artifacts_back,
)
from .slash_meta import _HANDLED, _cmd_agent, _cmd_backend, _cmd_status, _handle_slash
# Message-processing pipeline (extracted to keep main under budget).  Re-exported
# so tests importing these from main keep working.
from .message_flow import (
    _extract_msg_parts,
    _extract_ref_text,
    _format_ref_prompt,
    _process_batch_body,
    _process_message_body,
    _process_message_impl,
    login_flow,
)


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
    # v1.18.0: "llm" (default, existing dangerous prompts) or "memory_wipe".
    # The confirm branch dispatches on this so /memory wipe never reaches the LLM.
    action: str = "llm"


pending_confirm: PendingConfirm | None = None


# Slash 处理器内部信号：该指令已完整处理（如 /agent 进入确认流程），调用方直接 return
# 重登录/关闭前等待在途消息任务的最长时间
_DRAIN_TIMEOUT_S = 90.0

# 后台任务强引用集合（事件循环只持弱引用，防止任务被 GC 提前回收）
_background_tasks: set = set()

# 当前 client generation 内由 _fire_interrupt_merge_notice 创建的发送任务。
# 与 msg_tasks 一并在 main_loop 的 finally 中排空/取消后再关闭 client，避免
# 轻提示在 client 已关闭后才重试。
_active_msg_tasks: set = set()

# 每轮回传给用户的产物上限：超出只发前 N 个并合并提示（防单轮刷屏/滥用）。
# 单次批量合并中并发预取媒体的上限:把同时驻留的解密媒体缓冲限制在 3 份。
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


async def _run_llm(prompt: str) -> RunResult:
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
        return RunResult(
            text=format_error("缺少依赖", str(e)),
            status=RunStatus.ERROR, error_category=ErrorCategory.ENV_INIT,
            backend=backend,
        )


# ---------------------------------------------------------------------------
# Single-user reply plumbing (extracted to wechatbridge.outbox in Commit 3)
#
# The bridge serves exactly ONE WeChat user. iLink only accepts replies that
# carry a context_token handed out with an inbound message, and that token
# expires. Two invariants protect against silent reply loss:
#   1. ``_latest_context_token`` always holds the token of the newest inbound
#      (authenticated) message; every user-facing send goes through
#      ``send_to_user`` / ``send_media_to_user`` below, which prefer it.
#   2. If iLink still rejects a send as TOKEN_INVALID and no fresher token is
#      available, the payload is appended to a durable outbox and flushed with
#      the next inbound message's token — never silently discarded.
#
# The token state lives in ``wechatbridge.outbox`` but ``main`` remains its
# single source of truth (S10): the outbox functions read/write
# ``main._latest_context_token`` / ``main._last_inbound_user`` via
# ``sys.modules`` on every access, so we keep real module-level slots here.
# ---------------------------------------------------------------------------

_latest_context_token: str = ""
_last_inbound_user: str = ""

# One-shot "progress" notice copy (fire-and-forget; failures must never affect
# the flow). The elapsed seconds and /stop hint are filled in by the watcher.
_PROGRESS_NOTICE_TEXT = "*处理中（已用 {elapsed}s）· 发 `/stop` 可随时中止*"

# Message shown when a new message coalesces into an in-flight run that has
# already been thinking for a while (>= 5s). Runs < 5s stay fully silent.
_INTERRUPT_MERGE_NOTICE = "*已合并新消息，正在重新思考…*"
_INTERRUPT_MERGE_SILENT_S = 5.0


# ---- Outbox / token symbols re-exported from wechatbridge.outbox ---------
from .outbox import (
    OutboxState,
    _default_reply_to,
    _deliver_now,
    _outbox_append,
    _outbox_load,
    _outbox_load_state,
    _outbox_save,
    _outbox_save_state,
    _reset_outbox_state_for_tests,
    _send_text_chunks,
    flush_pending_replies,
    get_latest_context_token,
    remember_context_token,
    reset_context_token,
    send_media_to_user,
    send_to_user,
)
from .outbox import _OUTBOX_MEDIA, _OUTBOX_TEXT  # noqa: F401 (test re-export)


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
) -> RunResult:
    """Run the LLM with upstream throttle retry (strategy A).

    ``classify_upstream_failure`` recognises the bridge-formatted 🔔 限流 /
    额度相关 bubbles; a throttle is retried after ``config.upstream_backoff``
    up to ``config.upstream_retry_max`` (throttle) /
    ``config.upstream_quota_retry_max`` (quota) extra times. The “🔔 上游繁忙，
    正在重试” notice is sent AT MOST ONCE per turn (repeat retries stay silent
    to avoid spamming the single user).

    Pure local slash commands must not call this helper.
    """
    # Seam 3: set user_text BEFORE assembling so PromptContext sees the full
    # value on batch/voice/confirm turns too.
    rec = _current_record()
    if rec is not None:
        rec.user_text = prompt
    # v1.18.0: capture the pre-assembly prompt so the injected
    # [可能相关的历史 ...] block is never written back into next turn's memory.
    if rec is not None:
        rec.pre_assembly_user_text = prompt
    from . import tavern_rp
    if tavern_rp.is_direct_rp_active():
        res = await tavern_rp.run_direct_rp_turn(prompt, session_dir=get_session_dir())
        if rec is not None:
            rec.run_result = res
            rec.backend = res.backend or _get_backend()
            rec.user_text = prompt
        return res
    # Seam 1: assemble prompt ONCE at the guard entry, before the retry loop.
    # Runs after is_dangerous (gate_and_run / confirm branch), so injected
    # context never participates in the dangerous-command gate.  Zero providers
    # is byte-for-byte identity.
    prompt = await assemble_prompt(prompt, _turn_prompt_ctx(from_user))
    retry_max = max(0, int(getattr(config, "upstream_retry_max", 2) or 0))
    quota_retry_max = max(0, int(getattr(config, "upstream_quota_retry_max", 0) or 0))
    backoff = list(getattr(config, "upstream_backoff", None) or [2, 5, 12])
    if not backoff:
        backoff = [2, 5, 12]
    # Loop bound uses the larger budget; per-kind check decides early exit.
    total_attempts = max(retry_max, quota_retry_max) + 1
    retry_notice_sent = False

    def _record(res):
        rec = _current_record()
        if rec is not None:
            rec.run_result = res
            rec.backend = res.backend or _get_backend()
            rec.user_text = prompt  # seam 3: guard is every path's convergence
        return res

    for attempt in range(total_attempts):
        res = coerce_run_result(await _run_llm(prompt))
        kind = res.upstream_failure_kind
        if kind is None:
            return _record(res)

        backend = _get_backend()
        kind_retry_max = quota_retry_max if kind == "quota" else retry_max
        # Long-term quota is never retryable regardless of a (mis)configured
        # quota_retry_max. The status already encodes QUOTA (covers every
        # quota title), so no card-text inspection is needed here.
        if kind == "quota":
            kind_retry_max = 0
        logger.warning(
            "upstream_throttle user=%s attempt=%d/%d backend=%s kind=%s",
            from_user, attempt + 1, kind_retry_max + 1, backend, kind,
        )

        if attempt >= kind_retry_max:
            return _record(res)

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

    return _record(res)


# ---------------------------------------------------------------------------
# Dangerous-confirmation gate / backend dispatch
# ---------------------------------------------------------------------------
async def gate_and_run(
    client,
    from_user,
    context_token,
    prompt,
    *,
    display_prompt: str | None = None,
) -> RunResult | None:
    """Check prompt with is_dangerous; if dangerous, ask for confirmation.

    Returns (reply, artifacts) on safe prompt, None if confirmation asked.

    ``display_prompt`` (optional) is what the user sees in the confirm bubble;
    the stored/executed prompt remains ``prompt`` (execution path unchanged).
    """
    rec = _current_record()
    if rec is not None:
        rec.user_text = prompt
    if is_dangerous(prompt):
        global pending_confirm
        pending_confirm = PendingConfirm(
            prompt=prompt,
            expire_at=time.time() + config.pending_confirm_ttl,
        )
        shown = display_prompt if display_prompt is not None else prompt
        confirm_res = await send_to_user(
            client,
            (
                format_warn('危险操作确认', f'```\n{shown}\n```\n\n- 回复 **{config.confirm_token}** → 执行\n- 回复其他 → 取消')
            ),
            context_token=context_token,
            to_user=from_user,
        )
        if rec is not None:
            rec.send_ok = send_succeeded(confirm_res)
        logger.warning(
            "[AUDIT] dangerous prompt pending confirmation: user=%s prompt=%.200s",
            from_user,
            redact_sensitive_text(prompt, get_session_dir()),
        )
        return None
    return await _run_llm_with_guard(client, from_user, context_token, prompt)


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

    # Seam 3: single-trigger post-run hook via ContextVar.  Set a fresh TurnRecord
    # for this turn; the finally block fires hooks exactly once on EVERY return
    # path (confirm cancel, media error, result None, /stop, batch).  CancelledError
    # is re-raised so relogin's msg_tasks drain can still cancel the serial worker.
    _turn_token = current_turn.set(TurnRecord())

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
    except asyncio.CancelledError:
        # /stop or relogin drain cancelled this turn mid-flight: mark the
        # record BEFORE the post-run hook fires so memory ingest (and any
        # other persisting hook) skips a half-finished turn, then propagate.
        _cancelled_rec = current_turn.get()
        if _cancelled_rec is not None:
            _cancelled_rec.cancelled = True
        raise
    finally:
        if _progress_task is not None:
            _progress_task.cancel()
            try:
                await _progress_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        # Post-run hook fires in the SAME serial worker, after reply + artifacts
        # have been dispatched by the body.  Never let a hook failure break the
        # message flow; CancelledError must propagate.
        rec = current_turn.get()
        try:
            await fire_post_run(rec)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("post-run hook failed (isolated)")
        finally:
            current_turn.reset(_turn_token)


# ---------------------------------------------------------------------------
# Scratch TTL cleanup
# ---------------------------------------------------------------------------

def clean_scratch():
    """Remove old global scratch files and session workspace media."""
    scratch_dir = config.agy_scratch_dir
    # Option A: an empty agy_scratch_dir means "disabled" — never touch a
    # shared host directory.  The real per-session scratch is cleaned below
    # via clean_session_media() (instance-scoped).
    if not scratch_dir:
        scratch_dir = ""
    if scratch_dir and os.path.isdir(scratch_dir):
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


def _setup_memory() -> None:
    """Lazily import + register persistent memory (no-op when disabled)."""
    try:
        from .memory import setup_memory
        setup_memory()
    except Exception:
        logger.exception("setup_memory failed (isolated)")


def _teardown_memory() -> None:
    """Lazily import + unregister persistent memory."""
    try:
        from .memory import teardown_memory
        teardown_memory()
    except Exception:
        logger.exception("teardown_memory failed (isolated)")


def _load_updates_buf(client) -> str:
    """Read persisted get_updates_buf safely (returns "" for MagicMock states)."""
    state = getattr(client, "state", None)
    raw = getattr(state, "get_updates_buf", "")
    return raw if isinstance(raw, str) else ""


def _persist_updates_buf(client, buf: str) -> None:
    """Persist get_updates_buf onto real ILinkState only (never touches test mocks)."""
    if not isinstance(buf, str) or not buf:
        return
    state = getattr(client, "state", None)
    if not isinstance(state, ILinkState):
        return
    if not state.bot_token or state.get_updates_buf == buf:
        return
    state.get_updates_buf = buf
    state.save()


async def main_loop(stop_event: asyncio.Event | None = None) -> None:
    """Main daemon loop: manages state, QR login, and message receiving."""
    ensure_runtime_dirs()
    # 同步文件遍历放到线程池，避免阻塞事件循环
    await asyncio.to_thread(clean_scratch)
    if config.update_check_enabled:
        _spawn_bg(update_check_loop())
    _spawn_bg(periodic_clean_scratch())
    # Seam 5: process-level background worker, started ONCE outside the loop.
    # It never enters msg_tasks, never references client, never touches
    # _serialize_lock; bounded shutdown happens in the outer finally below.
    start_background_worker()
    # v1.18.0: register memory provider + post-run hook (no-op when
    # WECHATBRIDGE_MEMORY=off: zero registration, no directory created).
    await asyncio.to_thread(_setup_memory)

    if stop_event is None:
        stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    sigterm_installed = False

    def _on_sigterm() -> None:
        if not stop_event.is_set():
            logger.info("收到 SIGTERM 信号，开始优雅停机并排空在途消息...")
            stop_event.set()

    if hasattr(signal, "SIGTERM"):
        try:
            loop.add_signal_handler(signal.SIGTERM, _on_sigterm)
            sigterm_installed = True
        except (NotImplementedError, RuntimeError, ValueError):
            sigterm_installed = False

    try:
        await _main_loop_inner(stop_event)
    finally:
        if sigterm_installed:
            try:
                loop.remove_signal_handler(signal.SIGTERM)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
        if stop_event.is_set() and _background_tasks:
            bg = list(_background_tasks)
            for t in bg:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*bg, return_exceptions=True)
        await shutdown_background()
        await asyncio.to_thread(_teardown_memory)


async def _main_loop_inner(stop_event: asyncio.Event | None = None) -> None:
    """Inner daemon loop body; kept separate for seam-5 bounded shutdown."""
    if stop_event is None:
        stop_event = asyncio.Event()
    while not stop_event.is_set():
        client = ILinkClient()
        # 本轮 client 的在途消息任务（强引用持有，relogin/停机前排空，避免拿死连接发消息）
        msg_tasks: set = set()
        # 串行 worker 在登录成功后创建；登录失败路径下为 None（finally 需判空）。
        worker = None
        get_updates_buf = ""
        try:
            state_loaded = client.state.load()

            if not state_loaded or not client.state.bot_token:
                if stop_event.is_set():
                    break
                try:
                    success = await login_flow(client)
                except Exception as e:
                    # 网络抖动/服务端异常不应直接杀死 daemon
                    logger.exception("登录流程异常，5 秒后重试: %s", e)
                    if stop_event.is_set():
                        break
                    await asyncio.sleep(5)
                    continue
                if not success:
                    logger.warning("扫码超时，3 秒后重新获取二维码等待扫码")
                    if stop_event.is_set():
                        break
                    await asyncio.sleep(3)
                    continue

            baseurl = client.state.baseurl
            bot_token = client.state.bot_token
            logger.info("开始长轮询 iLink 消息 (baseurl=%s)", baseurl)

            # One serial worker per client generation: joining msg_tasks means the
            # relogin/shutdown finally block drains/cancels it before client.close().
            _fail_waiters()
            worker = asyncio.create_task(_serial_worker(client))
            msg_tasks.add(worker)

            def _on_worker_done(_t, _tasks=msg_tasks, _w=worker):
                _tasks.discard(_w)
                _fail_waiters()

            worker.add_done_callback(_on_worker_done)

            # Inner loop: long-poll for messages (resume persisted cursor if any)
            get_updates_buf = _load_updates_buf(client)
            fail_delay = 0.5  # 网络异常指数退避，封顶 30s
            consecutive_errors = 0
            while not stop_event.is_set():
                try:
                    poll_task = asyncio.create_task(
                        client.get_updates(get_updates_buf, baseurl, bot_token)
                    )
                    stop_task = asyncio.create_task(stop_event.wait())
                    try:
                        await asyncio.wait(
                            {poll_task, stop_task},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    except BaseException:
                        if not poll_task.done():
                            poll_task.cancel()
                            try:
                                await poll_task
                            except BaseException:
                                pass
                        raise
                    finally:
                        if not stop_task.done():
                            stop_task.cancel()
                            try:
                                await stop_task
                            except asyncio.CancelledError:
                                pass
                    if stop_event.is_set():
                        if not poll_task.done():
                            poll_task.cancel()
                            try:
                                await poll_task
                            except (asyncio.CancelledError, Exception):
                                pass
                        break
                    msgs, new_buf = await poll_task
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
                    if stop_event.is_set():
                        break
                    # Network hiccup → 指数退避后重试
                    await asyncio.sleep(fail_delay)
                    fail_delay = min(fail_delay * 2, 30.0)
                    continue

                # Always update cursor with the server-returned value
                get_updates_buf = new_buf

                batch_tasks: list[asyncio.Task] = []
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
                        batch_tasks.append(t)
                    else:
                        logger.debug(
                            "跳过 message_type=%s", msg_type
                        )

                if batch_tasks:
                    batch_state = {"remaining": len(batch_tasks), "cancelled": False}
                    batch_buf = new_buf

                    def _on_batch_task_done(
                        task, _st=batch_state, _buf=batch_buf, _client=client
                    ):
                        if task.cancelled():
                            _st["cancelled"] = True
                        _st["remaining"] -= 1
                        if _st["remaining"] == 0 and not _st["cancelled"]:
                            _persist_updates_buf(_client, _buf)

                    for bt in batch_tasks:
                        bt.add_done_callback(_on_batch_task_done)
                elif not ((set(msg_tasks) | set(_active_msg_tasks)) - {worker}):
                    _persist_updates_buf(client, get_updates_buf)

                if not client.state.bot_token:
                    break

        except KeyboardInterrupt:
            logger.info("收到退出信号")
            raise
        finally:
            # 先排空/取消在途消息任务（含轻提示发送任务）；_serial_worker 永不自行
            # 结束，绝不能与消息任务一起 wait 到超时（空闲重登录会空等
            # _DRAIN_TIMEOUT_S），必须排除在外、之后单独 cancel 并 await 收口，
            # 再关连接，避免任务拿死 client 静默失败。
            still_pending: set = set()
            drain_set = (set(msg_tasks) | set(_active_msg_tasks)) - {worker}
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
            if not still_pending and get_updates_buf:
                _persist_updates_buf(client, get_updates_buf)
            _active_msg_tasks.clear()
            if worker is not None:
                worker.cancel()
                try:
                    await worker
                except asyncio.CancelledError:
                    pass
                except Exception as e:
                    # A worker that died on its own error must not skip the
                    # connection close below (leaked socket / half-open
                    # session). Drain order stays: drain first, cancel last.
                    logger.exception(
                        "串行 worker 异常退出，继续关闭连接: %s", e)
            await client.close()

        if stop_event.is_set():
            logger.info("优雅停机完成")
            break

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
    media_count: int = 0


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

        # Explicit full unpack — never a positional ``_rest[3]`` which is the
        # fragile ``has_video`` slot and drifts with the tuple layout.
        (text, image_media, file_media, _fn, _vt, has_voice, _unsup, _mc,
         image_count, video_count, ref_text, video_media, _vsize, _plen,
         has_video, primary_kind, _primary_media) = _extract_msg_parts(msg)
        stripped = text.strip()

        # Independent has_video marker: an empty-media / keyless type=5 item
        # still blocks slash-command interception (never a control command).
        # A first attachment with NO URL (image/file) is still a real media
        # item — its ``/stop``-style caption is a media error, NOT a control
        # command, so it must not cancel the active task ahead of the body.
        if stripped.startswith("/") and primary_kind is None and not has_video and video_count == 0 and _mc == 0:
            cmd = stripped.split(maxsplit=1)[0].lower()
            if cmd == "/stop":
                return _InboundMsgInfo(kind="stop", from_user=from_user)
            return _InboundMsgInfo(kind="control", from_user=from_user)

        pending = pending_confirm
        if pending is not None and time.time() < pending.expire_at:
            return _InboundMsgInfo(kind="control", from_user=from_user)

        has_content = bool(stripped or image_media or file_media or has_video or has_voice or ref_text)
        if not has_content:
            return _InboundMsgInfo(kind="passthrough", from_user=from_user)

        # The batch merge cap (batch_max_images) counts only images and videos:
        # plain documents (type == 4) are NOT bound by that cap and must keep
        # their original coalescing behaviour. ``_mc`` from _extract_msg_parts
        # includes plain files, so recompute an image+video-only count here.
        # ``video_count`` accumulates EVERY type=5 item on the same per-item
        # basis as ``image_count`` (2+ videos in one message = 2 cap units).
        merge_media_count = image_count + video_count

        return _InboundMsgInfo(
            kind="coalesceable",
            from_user=from_user,
            is_media=bool(primary_kind),
            image_count=image_count,
            media_count=merge_media_count,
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
            # Videos count toward the SAME merge cap (batch_max_images) so a
            # pure-video burst cannot flood one gather inside the debounce window.
            media_count = sum(_inspect_inbound_msg(m).media_count for m, _ in batch)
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
            media_count = first_info.media_count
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
                # Media merge cap counts images AND videos together (one cap,
                # no unbounded pure-video gather inside the debounce window).
                nxt_media = nxt_info.media_count
                if nxt_media > 0 and media_count > 0 and (media_count + nxt_media) > max_imgs:
                    # Keep the familiar wording for an image-only burst; use
                    # neutral wording whenever a video is involved so a
                    # pure-video batch never claims it hit an image limit.
                    has_videos = (
                        media_count > img_count
                        or nxt_media > nxt_info.image_count
                    )
                    if has_videos:
                        split_notice = (
                            f"单批媒体已达上限（最多 {max_imgs} 张图片/视频），"
                            "已自动分批处理。"
                        )
                    else:
                        split_notice = (
                            f"单批图片已达上限（最多 {max_imgs} 张），已自动分批处理。"
                        )
                    break
                _inbox.popleft()
                batch.append((nxt_msg, _nxt_waiter))
                img_count += nxt_info.image_count
                media_count += nxt_media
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
