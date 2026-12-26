"""Meta / informational slash commands (L5, Commit 4).

Migrated verbatim from ``main``: ``_HANDLED``, ``_handle_slash``,
``_cmd_backend``, ``_cmd_status`` and ``_cmd_agent``.  ``_cmd_agent`` routes
through ``main.gate_and_run`` via :func:`resolve_facade_attr` so the
dangerous-confirmation gate (S3 contract) stays a single entry point and
``mock.patch.object(main, "gate_and_run", ...)`` keeps working.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import re
import sys
import time

from . import __version__, tavern_rp
from .config import config
from .formatting import (
    format_error,
    format_info,
    format_ok,
    format_warn,
)
from .prefs import format_model_label
from .result import resolve_facade_attr
from .runner_common import (
    KNOWN_BACKENDS,
    clear_initialized,
    load_prefs,
    save_prefs,
    switch_backend_prefs,
)
from .update_check import format_update_hint

logger = logging.getLogger("wechatbridge")

# Signal: slash fully handled (e.g. /agent entered confirmation), caller returns.
_HANDLED = object()

# Optional per-turn caller context supplied by message_flow so /retry inherits
# the active message's from_user, patched session_dir resolver, and LLM guard.
_SLASH_FLOW_CTX: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "slash_flow_ctx", default=None
)

_ORIG_CONFIG = config


def _facade(name: str, orig):
    return resolve_facade_attr("wechatbridge.main", name, orig, orig)


def _main_attr(name: str, fallback=None):
    mod = sys.modules.get("wechatbridge.main")
    return getattr(mod, name, fallback) if mod is not None else fallback


def _get_main_mod():
    """Return the live main module (importing it if needed)."""
    mod = sys.modules.get("wechatbridge.main")
    if mod is None:
        import importlib
        mod = importlib.import_module("wechatbridge.main")
    return mod


def _resolve_session_dir() -> str:
    from .workspace import get_session_dir
    fn = _facade("get_session_dir", get_session_dir)
    return fn()


def _clear_pending_confirm() -> None:
    mod = sys.modules.get("wechatbridge.main")
    if mod is not None:
        setattr(mod, "pending_confirm", None)


async def _handle_slash(
    client,
    text: str,
    context_token: str,
    *,
    stopped: bool = False,
    stopped_queued: int = 0,
):
    """Dispatch slash command to the active backend's handler.

    /backend and /agent are meta commands handled here, not sent to a backend.

    Return contract (S3):
      str       — used directly as reply text
      RunResult — result of a confirmed gated execution (never truth-test it;
                  use ``.ok`` / ``.failed`` / ``.is_empty`` / ``is None``)
      None      — D class passthrough: caller sends raw text to gate_and_run
      _HANDLED  — fully handled (e.g. /agent entered confirmation), caller returns
    """
    parts = text.strip().split(maxsplit=1)
    cmd = parts[0].lower() if parts else ""
    args = parts[1] if len(parts) > 1 else ""

    if cmd == "/rp":
        action = args.strip().lower() or "on"
        session_dir = _resolve_session_dir()
        if action in ("on", "off", "stop", "exit", "close"):
            _clear_pending_confirm()
        if (
            action in ("off", "stop", "exit", "close")
            and not tavern_rp.is_rp_mode_active()
            and load_prefs().get("rp_mode", False)
        ):
            rec = _current_rec()
            if rec is not None:
                rec.rp_turn = True
            reply = await tavern_rp.disable_rp_mode(session_dir)
            if not reply.get("ok"):
                return format_info("酒馆 RP 已关闭", "普通助手与持久记忆已恢复；酒馆清理未完成，请检查插件配置。")
            return tavern_rp._card_ok("酒馆 RP 已关闭", "普通助手与持久记忆已恢复；角色卡和剧情存档仍保留。")
        return await tavern_rp.handle_rp_command(args, session_dir)

    if tavern_rp.is_rp_mode_active() and cmd in tavern_rp.RP_SLASH_COMMANDS:
        return await tavern_rp.handle_rp_slash_command(text, _resolve_session_dir())

    if cmd in ("/retry", "/reroll"):
        if not tavern_rp.is_rp_mode_active():
            return format_info("酒馆 RP", "仅在角色扮演模式（`/rp on`）下可用。")
        return await _cmd_rp_retry(client, args, context_token)

    if cmd == "/stop":
        if stopped:
            return format_info("已停止当前任务")
        if stopped_queued > 0:
            return format_info(f"已取消 {stopped_queued} 条待处理消息")
        return format_info("当前没有正在执行的任务")

    if cmd == "/status":
        res = _cmd_status()
        if tavern_rp.is_rp_mode_active():
            state = await tavern_rp.call_tavern("status", session_dir=_resolve_session_dir())
            detail = tavern_rp.status_detail(state) if state.get("ok") else "状态暂不可用"
            res += "\n- RP 模式: 开启（" + detail + "）"
        return res

    if cmd == "/backend":
        was_rp_active = tavern_rp.is_rp_mode_active()
        had_rp_flag = was_rp_active or bool(load_prefs().get("rp_mode", False))
        target_backend = args.strip().lower()
        res = _cmd_backend(args)
        if _is_success_card(res):
            _clear_pending_confirm()
            switched_away = (
                (target_backend in KNOWN_BACKENDS and target_backend != "agy")
                or load_prefs().get("backend") != "agy"
            )
            if had_rp_flag and switched_away and tavern_rp.get_rp_provider() == "agy":
                await tavern_rp.disable_rp_mode(_resolve_session_dir())
                if was_rp_active:
                    res += "\n\n（新引擎不支持酒馆插件，已自动关闭 RP 模式。）"
        return res

    if cmd in ("/agent", "/planning", "/persona") and tavern_rp.is_rp_mode_active():
        return format_info(
            "RP 模式",
            f"角色扮演模式下不可使用 `{cmd}`，发送 `/rp off` 退出后再使用。",
        )

    if cmd == "/agent":
        return await _cmd_agent(client, args, context_token)

    if cmd == "/version":
        cfg = _facade("config", _ORIG_CONFIG)
        backend = _main_attr("_get_backend", lambda: "")()
        return (
            format_info(
                '版本信息',
                f'当前版本: `{__version__}`\n实例: `{cfg.instance}`  引擎: `{backend}`',
            )
        ) + format_update_hint()

    # RP mode isolates daily memory completely: block slash entry points too
    # so they never touch memory.db while RP is active.
    if cmd in ("/recall", "/memory") and tavern_rp.is_rp_mode_active():
        return format_info(
            "RP 模式",
            "RP 模式下日常记忆已隔离，发送 `/rp off` 退出后再使用 `/recall` 或 `/memory`。",
        )

    # v1.18.0: persistent-memory commands are handled here (before any backend
    # dispatch) so all five backends get identical behaviour with zero backend
    # file changes.  When memory is OFF they still return a local card and are
    # NEVER forwarded to the backend LLM (A2 / Q3 user decision).
    if cmd == "/recall":
        return await _cmd_recall(args)
    if cmd == "/memory":
        return await _cmd_memory(client, args, context_token)

    backend = _main_attr("_get_backend", lambda: "")()
    try:
        if backend == "grok":
            from .grok import handle_grok_slash_command
            res = await handle_grok_slash_command(text)
        elif backend == "codex":
            from .codex import handle_codex_slash_command
            res = await handle_codex_slash_command(text)
        elif backend == "dsh":
            from .dsh import handle_dsh_slash_command
            res = await handle_dsh_slash_command(text)
        elif backend == "pig":
            from .pig import handle_pig_slash_command
            res = await handle_pig_slash_command(text)
        else:
            from .agy import handle_slash_command
            res = await handle_slash_command(text)
    except (ImportError, ModuleNotFoundError) as e:
        return format_error("缺少依赖", str(e))

    # v1.18.0: /new and /clear mark a session epoch boundary only on a
    # successful (non-error) backend card.  Error cards (🔴) must not advance it.
    if cmd in ("/new", "/clear") and _is_success_card(res):
        rec = _current_rec()
        if tavern_rp.is_rp_mode_active():
            res += "\n\n角色卡与剧情楼层仍保留；新开周目请用 /slot new。"
        elif rec is not None:
            rec.epoch_boundary = True
    # v1.18.0: enrich /help with the memory command block only when memory is
    # enabled; OFF state is byte-for-byte unchanged.
    if cmd == "/help":
        res = _inject_memory_help(res)
        if tavern_rp.is_rp_mode_active() and isinstance(res, str):
            res = re.sub(r"\n- `/planning`[^\n]*", "", res)
            res = re.sub(r"\n\*\*工具\*\*\n.*?(?=\n\*\*其他\*\*\n)", "\n", res, flags=re.S)
            block = ("\n**酒馆角色扮演 (RP 模式)**\n"
                     "- `/rp off|status` — 退出 / 查看 RP 状态\n"
                     "- `/rp engine|model|thinking|api` — 切换直连引擎与 API 配置\n"
                     "- `/cards` / `/card` / `/slots` / `/slot` — 角色与周目\n"
                     "- `/presets` / `/preset` — 预设列表与切换（off 关闭）\n"
                     "- `/lorebooks` / `/lorebook` — 外部世界书列表与开关（off 全关）\n"
                     "- `/rollback [步数]` / `/retry [新内容]` — 多步撤回 / 原话或改词重刷（别名 `/reroll`）\n"
                     "- `/mvu` / `/state` / `/last` / `/format` / `/ping` / `/regex` — 零 Token 管理\n"
                     "- 直接发文件支持角色卡/预设/世界书/正则 JSON（PNG 角色卡也可）\n\n")
            res = res.replace("\n**其他**\n", block + "**其他**\n", 1)
    return res


def _current_rec():
    """Current turn record (seam 3), if inside process_message."""
    from .postrun import current_turn
    return current_turn.get()


def _is_success_card(res) -> bool:
    """True only for a non-error backend card.

    Rejects both 🔴 error cards and 🟡 warning cards (oracle O2): neither may
    advance the epoch boundary. Also rejects non-str / empty results.
    """
    return (
        isinstance(res, str)
        and bool(res)
        and not res.lstrip().startswith("🔴")
        and not res.lstrip().startswith("🟡")
    )


def _memory_disabled_card() -> str:
    return format_info(
        "持久记忆未启用",
        "请在实例 `.env` 中设置 `WECHATBRIDGE_MEMORY=on` 并重启服务。",
    )


def _inject_memory_help(res):
    """Insert the persistent-memory help block when memory is enabled."""
    if not isinstance(res, str):
        return res
    cfg = _facade("config", _ORIG_CONFIG)
    if not getattr(cfg, "memory_enabled", False):
        return res
    anchor = "\n**其他**\n"
    if anchor not in res:
        return res
    block = (
        "**持久记忆**\n"
        "- `/recall on|off|status|last` — 自动召回开关 / 状态 / 最近一次召回\n"
        "- `/memory stats` — 查看本实例记忆统计\n"
        "- `/memory reindex [stop]` — 补算向量索引（可中断）\n"
        "- `/memory forget <关键词|#id>` — 删除匹配的历史记忆\n"
        "- `/memory wipe` — 清空本实例全部记忆（需二次确认）\n\n"
    )
    return res.replace(anchor, "\n" + block + "**其他**\n", 1)


def _fmt_recall_status(s: dict) -> str:
    detail = (
        f"实例自动召回：{s.get('enabled', 'on')}\n"
        f"当前纪元：{s.get('epoch', 1)}\n"
        f"近期排除：最近 {s.get('exclude_recent_turns', 10)} 轮 / "
        f"{s.get('exclude_recent_minutes', 30)} 分钟（仅当前纪元）\n"
        f"索引模式：{s.get('fts_mode', 'like')}\n"
        f"最多注入：{s.get('max_items', 3)} 条 / 预算 {s.get('budget_bytes', 2400)} 字节\n"
        f"半衰期：{s.get('half_life_days', 90)} 天 / 图片 Hamming ≤ {s.get('image_hamming', 6)}"
    )
    detail += _vector_status_lines(s)
    return format_info("自动召回状态", detail)


def _fmt_last_recall(snap: dict) -> str:
    ts = snap.get("ts", 0)
    when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts else "从未"
    injected = snap.get("injected", False)
    reason = snap.get("reason", "")
    lines = [f"最近一次：{when}", f"是否注入：{'是' if injected else '否'}"]
    if not injected and reason:
        lines.append(f"未注入原因：{reason}")
    for c in snap.get("candidates", [])[:5]:
        tid = c.get("turn_id", c.get("id", "?"))
        date = c.get("date", "")
        c_reason = c.get("reason", "")
        cov_chars = c.get("covered_chars", 0)
        cov_ratio = float(c.get("coverage_ratio", 0.0))
        fscore = float(c.get("final_score", c.get("score", 0.0)))
        admitted = c.get("admitted", True)
        rej = c.get("reject_reason", "")
        verdict = "准入" if admitted else f"拒绝({rej or 'rejected'})"
        date_prefix = f"{date} · " if date else ""
        diagnostic = ""
        if c.get("cosine") is not None:
            diagnostic += f" · 余弦 {float(c['cosine']):.3f}"
        if c.get("modality"):
            diagnostic += f" · 模态 {c['modality']}"
        if c.get("rerank"):
            diagnostic += f" · 复核 {c['rerank']}"
        lines.append(
            f"#{tid} · {date_prefix}{c_reason} · 覆盖 {cov_chars}字({cov_ratio:.0%}) "
            f"· 得分 {fscore:.3f} · {verdict}{diagnostic}"
        )
    return format_info("最近一次召回", "\n".join(lines))


def _vector_status_lines(s: dict) -> str:
    """Append v1.19 vector / reindex / budget / diagnostic lines when present."""
    if not any(k in s for k in ("embed_provider", "embed_model", "embed_dim")):
        return ""  # none path: byte-for-byte unchanged
    lines = [
        f"向量模型：{s.get('embed_model', '') or '无'}（{s.get('embed_provider', 'none')}，"
        f"{s.get('embed_dim', 0)} 维）",
        f"索引覆盖：轮次 {s.get('indexed_turns', 0)} / 图片 {s.get('indexed_media', 0)}",
    ]
    if s.get("reindex_total", 0) or s.get("reindex_running"):
        lines.append(
            f"索引补算：{s.get('reindex_processed', 0)}/{s.get('reindex_total', 0)}"
            f"{'（进行中）' if s.get('reindex_running') else ''}"
        )
    limit = int(s.get("tokens_limit", 0) or 0)
    if limit:
        lines.append(f"当日用量：{s.get('tokens_used', 0)}/{limit} token")
    if s.get("rerank_enabled") is not None:
        lines.append(f"复核：{'开' if s.get('rerank_enabled') else '关'}")
    return "\n" + "\n".join(lines)


def _fmt_memory_stats(s: dict) -> str:
    detail = (
        f"历史轮次：{s.get('turns', 0)}\n"
        f"当前纪元：{s.get('epoch', 1)}\n"
        f"归档媒体：{s.get('media', 0)} 个 / {s.get('media_bytes', 0) // 1024} KiB\n"
        f"数据库大小：{s.get('db_bytes', 0) // 1024} KiB\n"
        f"自动召回：{s.get('recall_enabled', 'on')}"
    )
    detail += _vector_status_lines(s)
    return format_info("持久记忆统计", detail)


async def _cmd_recall(args: str):
    """Handle /recall on|off|status|last (A2: always intercepted)."""
    cfg = _facade("config", _ORIG_CONFIG)
    if not getattr(cfg, "memory_enabled", False):
        return _memory_disabled_card()
    from .memory import last_recall, recall_status, set_recall_enabled

    sub = args.strip().lower()
    try:
        if sub == "on":
            await asyncio.to_thread(set_recall_enabled, True)
            return format_ok("自动召回已开启")
        if sub == "off":
            await asyncio.to_thread(set_recall_enabled, False)
            return format_ok("自动召回已关闭")
        if sub == "last":
            return _fmt_last_recall(await asyncio.to_thread(last_recall))
        return _fmt_recall_status(await asyncio.to_thread(recall_status))
    except Exception:
        logger.warning("/recall failed (isolated)")
        return format_error("记忆操作失败", "读取召回状态时出错，请稍后重试。")


async def _cmd_memory(client, args: str, context_token: str):
    """Handle /memory stats|forget <kw|#id>|wipe (A2: always intercepted)."""
    cfg = _facade("config", _ORIG_CONFIG)
    if not getattr(cfg, "memory_enabled", False):
        return _memory_disabled_card()
    try:
        return await _cmd_memory_inner(client, args, context_token, cfg)
    except Exception:
        logger.warning("/memory failed (isolated)")
        return format_error("记忆操作失败", "执行记忆操作时出错，请稍后重试。")


async def _cmd_memory_inner(client, args: str, context_token: str, cfg):
    from .memory import memory_forget, memory_reindex, memory_stats

    parts = args.strip().split(maxsplit=1)
    sub = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""

    if sub == "reindex":
        stop = rest.strip().lower() in ("stop", "cancel")
        status = await asyncio.to_thread(memory_reindex, stop)
        if stop:
            return format_ok("索引补算已请求中断", "后台补算将在当前条目完成后停止。")
        if status.get("already_running"):
            return format_info("索引补算进行中", "补算任务已在运行，请稍后用 `/memory stats` 查看进度。")
        if not status.get("running") and status.get("total", 0) == 0:
            return format_info(
                "索引补算",
                "当前未启用向量索引（或无需补算）。设置 `WECHATBRIDGE_EMBED_PROVIDER` 后才会计算向量。",
            )
        return format_ok("索引补算已启动", "后台正在为缺失或模型不一致的条目补算向量，用 `/memory stats` 查看进度。")

    if sub == "wipe":
        pending_cls = _main_attr("PendingConfirm")
        if pending_cls is None:
            return format_error("记忆操作失败", "当前环境不支持二次确认。")
        pending = pending_cls(
            prompt="/memory wipe",
            expire_at=time.time() + int(getattr(cfg, "pending_confirm_ttl", 300)),
            action="memory_wipe",
        )
        setattr(_get_main_mod(), "pending_confirm", pending)
        display = (
            f"确认清空本实例持久记忆？\n\n"
            f"确认口令：`{getattr(cfg, 'confirm_token', 'y')}`。\n"
            f"发送其它内容取消。\n\n"
            f"> {format_warn('清空持久记忆确认', '此操作不可撤销，将删除本实例全部历史记忆。')}"
        )
        send_to_user = _main_attr("send_to_user")
        default_reply_to = _main_attr("_default_reply_to")
        to_user = default_reply_to(client) if callable(default_reply_to) else ""
        result = await send_to_user(
            client, display, context_token=context_token, to_user=to_user
        )
        rec = _current_rec()
        if rec is not None:
            from .ilink import send_succeeded
            rec.send_ok = send_succeeded(result)
        logger.info("[AUDIT] /memory wipe pending for user=%s", to_user)
        return _HANDLED

    if sub == "forget":
        if not rest:
            return format_error("用法错误", "`/memory forget <关键词|#id>`")
        m = re.fullmatch(r"#(\d+)", rest)
        if m:
            deleted = await asyncio.to_thread(memory_forget, None, int(m.group(1)))
        else:
            deleted = await asyncio.to_thread(memory_forget, rest, None)
        return format_ok("记忆删除完成", f"已删除 {deleted} 条匹配的历史记忆。")
    return _fmt_memory_stats(await asyncio.to_thread(memory_stats))


def _cmd_backend(args: str) -> str:
    """Handle /backend <agy|grok|codex|dsh|pig> — switch the CLI backend."""
    cfg = _facade("config", _ORIG_CONFIG)
    name = args.strip().lower()
    if not name:
        prefs = load_prefs()
        current = prefs.get("backend", cfg.backend)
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
        model_label = _PIG_MODEL_ID
    if old != new:
        get_session_dir = _main_attr("get_session_dir")
        session_dir = get_session_dir()
        clear_initialized(session_dir, backend=new)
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


_KNOWN_EFFORT_LEVELS = frozenset({
    "off", "none", "minimal", "low", "medium", "high", "xhigh", "max",
})


def _cmd_status() -> str:
    """/status — render a compact status panel (never leak server paths)."""
    cfg = _facade("config", _ORIG_CONFIG)
    prefs = load_prefs()
    backend = prefs.get("backend", cfg.backend) or cfg.backend
    model = format_model_label(prefs.get("model", ""))
    if backend == "pig" and not prefs.get("model"):
        try:
            from .pig import PIG_MODEL_ID as _PID
            model = _PID
        except (ImportError, ModuleNotFoundError):
            pass
    raw_effort = prefs.get("effort")
    effort = raw_effort.strip() if isinstance(raw_effort, str) else ""
    planning = "开启" if prefs.get("mode") == "plan" else "关闭"
    try:
        add_dirs_n = len(prefs.get("add_dirs") or [])
    except (TypeError, AttributeError):
        add_dirs_n = 0
    try:
        get_session_dir = _main_attr("get_session_dir")
        workspace = os.path.basename(os.path.normpath(get_session_dir()))
    except (OSError, ValueError):
        workspace = "未知"
    try:
        from .outbox import _outbox_load
        backlog = len(_outbox_load())
    except Exception:
        backlog = 0
    if not effort:
        effort_line = ""
    elif effort.lower() in _KNOWN_EFFORT_LEVELS:
        effort_line = f"- 推理档位: `{effort.lower()}`\n"
    else:
        effort_line = "- 推理档位: `未知`\n"
    detail = (
        f"- 引擎: `{backend}`\n"
        f"- 模型: `{model}`\n"
        f"{effort_line}"
        f"- 规划模式: {planning}\n"
        f"- 额外目录: {add_dirs_n} · 工作区: `{workspace}`\n"
        f"- 待发队列: {backlog} 条\n"
        f"- 防抖: 文字 {cfg.batch_debounce_text_s}s / 媒体 {cfg.batch_debounce_media_s}s "
        f"/ 上限 {cfg.batch_debounce_max_s}s\n"
        f"- 打断窗口: {cfg.interrupt_window_s}s · 图片上限: {cfg.batch_max_images}\n"
        f"- 版本: `{__version__}`"
    )
    return format_info("当前状态", detail)


async def _cmd_agent(client, args: str, context_token: str):
    """Handle /agent <名称> <任务> — 调用子助手执行任务（经危险确认门）。"""
    cfg = _facade("config", _ORIG_CONFIG)
    if not cfg.enable_subagent:
        return format_info('该功能已禁用')
    if not args.strip():
        return format_error('缺少参数', '`/agent <名称> <任务>`')
    agent_parts = args.split(maxsplit=1)
    agent_name = agent_parts[0]
    agent_task = agent_parts[1] if len(agent_parts) > 1 else ""
    crafted = f"请用 invoke_subagent 调用 agent {agent_name} 执行任务：{agent_task}"
    display = (
        f"调用助手「{agent_name}」执行：{agent_task}"
        if agent_task
        else f"调用助手「{agent_name}」"
    )
    logger.info("Agent subcmd: agent=%s task=%.100s", agent_name, agent_task)
    gate_and_run = _main_attr("gate_and_run")
    default_reply_to = _main_attr("_default_reply_to")
    result = await gate_and_run(
        client, default_reply_to(client), context_token, crafted, display_prompt=display,
    )
    if result is None:
        return _HANDLED  # 已进入危险确认流程
    return result  # RunResult / tuple — never truth-test (S3)


async def _cmd_rp_retry(client, args: str, context_token: str):
    """Handle /retry [新内容] (alias /reroll) in active Tavern RP mode."""
    flow_ctx = _SLASH_FLOW_CTX.get()
    sess_fn = flow_ctx.get("get_session_dir") if isinstance(flow_ctx, dict) else None
    session_dir = sess_fn() if callable(sess_fn) else _resolve_session_dir()

    rec = _current_rec()
    if rec is not None:
        rec.rp_turn = True

    run_turn_fn = None
    if not tavern_rp.is_direct_rp_active():
        run_guard = flow_ctx.get("run_llm_with_guard") if isinstance(flow_ctx, dict) else None
        from_user = str(flow_ctx.get("from_user") or "") if isinstance(flow_ctx, dict) else ""
        if not callable(run_guard) and client is not None:
            main_mod = sys.modules.get("wechatbridge.main")
            cand_guard = getattr(main_mod, "_run_llm_with_guard", None) if main_mod is not None else None
            default_reply_to = getattr(main_mod, "_default_reply_to", None) if main_mod is not None else None
            if callable(cand_guard):
                run_guard = cand_guard
                if not from_user and callable(default_reply_to):
                    from_user = str(default_reply_to(client) or "")
        if callable(run_guard) and (client is not None or isinstance(flow_ctx, dict)):
            async def _guarded_agy_turn(prompt: str):
                return await run_guard(client, from_user, context_token, prompt)

            run_turn_fn = _guarded_agy_turn
        else:
            from .agy import run_agy

            run_turn_fn = run_agy

    res = await tavern_rp.execute_rp_retry(args, session_dir, run_turn_fn)
    if rec is not None and hasattr(res, "ok"):
        rec.run_result = res
        rec.backend = getattr(res, "backend", "") or rec.backend
    return res
