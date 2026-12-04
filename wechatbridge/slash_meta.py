"""Meta / informational slash commands (L5, Commit 4).

Migrated verbatim from ``main``: ``_HANDLED``, ``_handle_slash``,
``_cmd_backend``, ``_cmd_status`` and ``_cmd_agent``.  ``_cmd_agent`` routes
through ``main.gate_and_run`` via :func:`resolve_facade_attr` so the
dangerous-confirmation gate (S3 contract) stays a single entry point and
``mock.patch.object(main, "gate_and_run", ...)`` keeps working.
"""

from __future__ import annotations

import logging
import os
import sys

from . import __version__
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

_ORIG_CONFIG = config


def _facade(name: str, orig):
    return resolve_facade_attr("wechatbridge.main", name, orig, orig)


def _main_attr(name: str, fallback=None):
    mod = sys.modules.get("wechatbridge.main")
    return getattr(mod, name, fallback) if mod is not None else fallback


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

    if cmd == "/stop":
        if stopped:
            return format_info("已停止当前任务")
        if stopped_queued > 0:
            return format_info(f"已取消 {stopped_queued} 条待处理消息")
        return format_info("当前没有正在执行的任务")

    if cmd == "/status":
        return _cmd_status()

    if cmd == "/backend":
        return _cmd_backend(args)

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

    backend = _main_attr("_get_backend", lambda: "")()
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
    detail = (
        f"- 引擎: `{backend}`\n"
        f"- 模型: `{model}`\n"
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
