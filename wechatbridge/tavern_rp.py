"""Lightweight, local-only Tavern integration; no model calls in management paths."""
from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import tempfile
from pathlib import Path

from .config import config
from .formatting import format_error, format_info, format_ok
from .prefs import load_prefs, update_active_prefs
from .proc import terminate_process
from .workspace import get_session_dir, clear_initialized

PLUGIN_ITEMS = (
    "plugin.json", "hooks.json", "mcp_config.json", "package.json",
    "node_modules", "dist", "agents", "skills", "assets",
)
RP_SLASH_COMMANDS = frozenset({
    "/cards", "/card", "/slots", "/slot", "/mvu", "/state", "/last",
    "/rollback", "/format", "/ping", "/presets", "/preset", "/lorebooks", "/lorebook", "/regex",
})
_GUIDE = "请用微信「＋ → 文件」发送原版 .png 或 .json 角色卡，再用 /cards 或 /card 选择角色。"
_FAILURE = "酒馆操作未完成，请检查插件配置后重试。"
_MEDIA_ERRORS = {
    "WECHAT_IMAGE_COMPRESSED": "微信发图会压缩图片并丢失角色卡元数据。",
    "WECHAT_PNG_STRIPPED": "这张图片没有角色卡元数据，可能已被微信清除。",
    "PNG_NO_CARD_METADATA": "PNG 文件不含角色卡元数据。",
    "INVALID_CARD": "这不是有效的角色卡，请发送包含角色设定的 PNG / JSON 文件。",
    "INVALID_JSON": "JSON 文件格式无效，请发送原版角色卡。",
    "UNSUPPORTED_JSON": "未能识别为角色卡、预设、世界书或正则脚本，暂不支持导入第三方 ST 插件配置。",
    "INVALID_REGEX": "正则脚本为空，未导入任何脚本。",
}


def is_rp_mode_active() -> bool:
    prefs = load_prefs()
    return bool(prefs.get("rp_mode", False)) and prefs.get("backend", config.backend) == "agy"


def tavern_data_dir() -> str:
    return os.path.abspath(os.environ.get("WECHATBRIDGE_TAVERN_DATA_DIR") or
                           os.path.join(config.instance_path("data"), "tavern_data"))


def tavern_plugin_root() -> str:
    return os.environ.get("WECHATBRIDGE_TAVERN_PLUGIN_ROOT") or "/root/.gemini/config/plugins/tavern-in-agy"


def _private_dir(path: Path) -> None:
    # Refuse linked ancestors: only the final plugin_data entry is a link.
    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
        raise ValueError("unsafe runtime directory")
    if not path.exists():
        _private_dir(path.parent)
        path.mkdir(mode=0o700)
    if not path.is_dir():
        raise ValueError("unsafe runtime directory")


def _align_link(link: Path, target: Path) -> None:
    if link.is_symlink():
        if os.path.realpath(link) == os.path.realpath(target):
            return
        link.unlink()
    elif link.exists():
        raise ValueError("runtime entry is not a symlink")
    link.symlink_to(target)


def _update_plugin_config(path: Path, enabled: bool) -> None:
    if path.is_symlink():
        raise ValueError("unsafe plugin config")
    if not enabled and not path.exists():
        return
    data = json.loads(path.read_text()) if path.exists() else {}
    if not isinstance(data, dict) or not isinstance(data.get("plugins", {}), dict):
        raise ValueError("invalid plugin config")
    plugins = data.get("plugins", {})
    if not enabled and "tavern-in-agy" not in plugins:
        return
    plugins = data.setdefault("plugins", {})
    old = plugins.get("tavern-in-agy", {})
    old = old if isinstance(old, dict) else {}
    if old.get("enabled") is enabled:
        return
    plugins["tavern-in-agy"] = {**old, "enabled": enabled}
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".tavern-config-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as out:
            json.dump(data, out, ensure_ascii=False, indent=2)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def ensure_tavern_runtime(session_dir: str, rp_enabled: bool) -> str:
    """Mount only shallow links; never traverse/delete the host plugin tree."""
    session = Path(session_dir)
    gemini = session / ".gemini"
    cfg_dir = gemini / "config"
    wrapper = cfg_dir / "plugins" / "tavern-in-agy"
    cfg_file = cfg_dir / "config.json"
    data = Path(tavern_data_dir())
    # Validate existing ancestors even when disabling.
    for p in (session, gemini, cfg_dir, wrapper.parent):
        if p.is_symlink():
            raise ValueError("unsafe runtime directory")
    if wrapper.is_symlink():
        # A legacy whole-plugin link may be removed but never followed.
        wrapper.unlink()
    if rp_enabled:
        root = Path(tavern_plugin_root()).resolve()
        if not (root / "dist").is_dir() or not (root / "plugin.json").is_file():
            raise ValueError("plugin unavailable")
        _private_dir(data)
        _private_dir(wrapper)
        data.chmod(0o700)
        wrapper.chmod(0o700)
        for item in PLUGIN_ITEMS:
            target = root / item
            if target.exists():
                _align_link(wrapper / item, target)
        sidecars = wrapper / "sidecars"
        if sidecars.is_symlink():
            sidecars.unlink()
        elif sidecars.exists():
            raise ValueError("unexpected sidecars directory")
        plugin_data = gemini / "antigravity-cli" / "plugin_data"
        _private_dir(plugin_data)
        plugin_data.chmod(0o700)
        _align_link(plugin_data / "tavern-in-agy", data)
        _update_plugin_config(cfg_file, True)
    else:
        if wrapper.exists():
            for item in PLUGIN_ITEMS:
                link = wrapper / item
                if link.is_symlink():
                    link.unlink()
            pointer = wrapper / ".runtime-data-dir"
            if pointer.is_symlink() or (pointer.exists() and stat.S_ISREG(pointer.lstat().st_mode)):
                pointer.unlink()
            # Unknown files belong to the host/user; leave them untouched.
            if not any(wrapper.iterdir()):
                wrapper.rmdir()
        if cfg_dir.exists() and cfg_file.exists():
            _update_plugin_config(cfg_file, False)
    return str(data)


def with_node_heap_cap(options: str) -> str:
    options = re.sub(r"(?:^|\s)--max[-_]old[-_]space[-_]size(?:=|\s+)\d+", "", options)
    return (options.strip() + " --max-old-space-size=128").strip()


async def call_tavern(command: str, *args: str, session_dir: str) -> dict:
    """One JSON reply, 15s deadline; discard all external exception/stderr detail."""
    proc = None
    try:
        env = os.environ.copy()
        env.update(HOME=session_dir, TAVERN_DATA_DIR=tavern_data_dir(),
                   WECHATBRIDGE_TAVERN_PLUGIN_ROOT=str(Path(session_dir) / ".gemini/config/plugins/tavern-in-agy"))
        # The wrapper owns .runtime-data-dir; never import from the host directly.
        env["NODE_OPTIONS"] = with_node_heap_cap(env.get("NODE_OPTIONS", ""))
        proc = await asyncio.create_subprocess_exec(
            "node", str(Path(__file__).with_name("tavern_bridge_cli.mjs")), command, *args,
            cwd=session_dir, env=env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        stdout, _stderr = await asyncio.wait_for(proc.communicate(), timeout=15.0)
        reply = json.loads(stdout)
        if proc.returncode != 0 or not isinstance(reply, dict) or not isinstance(reply.get("ok"), bool):
            raise ValueError("invalid protocol")
        return reply
    except asyncio.CancelledError:
        if proc is not None and proc.returncode is None:
            await terminate_process(proc, graceful=False, pgid=proc.pid)
        raise
    except Exception:
        if proc is not None and proc.returncode is None:
            await terminate_process(proc, graceful=False, pgid=proc.pid)
        return {"ok": False, "code": "BRIDGE_ERROR", "message": _FAILURE}


def status_detail(reply: dict) -> str:
    return (f"角色: {reply.get('activeCardName') or '未选择'} · "
            f"存档: {reply.get('slotId') or 'default'} · #{reply.get('turnCount', 0)} 楼")


async def disable_rp_mode(session_dir: str) -> dict:
    # Isolation is retained by the turn snapshot even after persisting OFF.
    update_active_prefs(rp_mode=False)
    try:
        reply = await call_tavern("rp-off", session_dir=session_dir)
    finally:
        try:
            ensure_tavern_runtime(session_dir, False)
        except (OSError, ValueError):
            reply = {"ok": False, "code": "BRIDGE_ERROR"}
        clear_initialized(session_dir, backend="agy")
    return reply


async def handle_rp_command(args: str, session_dir: str) -> str:
    from .postrun import current_turn
    action = args.strip().lower() or "on"
    if action not in ("on", "off", "stop", "exit", "close", "status"):
        return format_info("酒馆 RP", "用法：/rp [on|off|status]")
    rec = current_turn.get()
    if rec is not None:
        rec.rp_turn = True
    if action == "status":
        if not is_rp_mode_active():
            return format_info("酒馆 RP", "RP 模式: 关闭")
        reply = await call_tavern("status", session_dir=session_dir)
        return format_info("酒馆 RP", "RP 模式: 开启\n" + status_detail(reply)) if reply.get("ok") else format_error("酒馆 RP", _FAILURE)
    if action in ("off", "stop", "exit", "close"):
        if not is_rp_mode_active():
            return format_info("酒馆 RP 已关闭", "当前已处于普通模式，无需重复关闭；角色卡和剧情存档仍保留。")
        reply = await disable_rp_mode(session_dir)
        if not reply.get("ok"):
            return format_info("酒馆 RP 已关闭", "普通助手与持久记忆已恢复；酒馆清理未完成，请检查插件配置。")
        return format_ok("酒馆 RP 已关闭", "普通助手与持久记忆已恢复；角色卡和剧情存档仍保留。")
    if load_prefs().get("backend", config.backend) != "agy":
        return format_info("酒馆 RP", "请先用 /backend agy 切换引擎。")
    try:
        ensure_tavern_runtime(session_dir, True)
        reply = await call_tavern("rp-on", session_dir=session_dir)
        if not reply.get("ok"):
            ensure_tavern_runtime(session_dir, False)
            return format_error("酒馆 RP", _FAILURE)
        update_active_prefs(rp_mode=True)
        clear_initialized(session_dir, backend="agy")
        return format_ok("酒馆 RP 已开启", status_detail(reply) + "\n" + _GUIDE + "\n/cards /slots /mvu /last /rollback /format")
    except (OSError, ValueError):
        return format_error("酒馆 RP", _FAILURE)


async def handle_rp_slash_command(text: str, session_dir: str) -> str:
    reply = await call_tavern("slash", "--text", text, session_dir=session_dir)
    if not reply.get("ok") or not reply.get("handled"):
        return format_error("酒馆 RP", _FAILURE)
    if reply.get("resetAgySession"):
        clear_initialized(session_dir, backend="agy")
    return reply.get("replyText") or format_info("酒馆 RP", "操作已完成。")


async def try_handle_rp_media(save_path: str, *, file_name: str, kind: str,
                              caption: str, session_dir: str) -> str | None:
    if kind == "file" and Path(file_name or save_path).suffix.lower() not in (".png", ".json"):
        return None
    reply = await call_tavern("import-card", "--file", save_path, "--name", file_name,
                              "--kind", kind, session_dir=session_dir)
    if reply.get("ok"):
        clear_initialized(session_dir, backend="agy")
        asset_type = reply.get("assetType", "card")
        if asset_type == "preset":
            return format_ok("预设已导入并激活", f"{reply.get('presetName', '预设')}\n"
                             f"提示词: {reply.get('promptCount', 0)} 段\n/presets 查看 · /preset off 关闭")
        if asset_type == "lorebook":
            return format_ok("世界书已导入并启用", f"{reply.get('lorebookName', '世界书')}\n"
                             f"词条: {reply.get('entryCount', 0)} 条 · 已启用: {reply.get('activeCount', 0)} 本\n"
                             "/lorebooks 查看 · /lorebook <序号> 切换启用/停用")
        if asset_type == "regex":
            names = "、".join(reply.get("names", [])[:20])
            return format_ok("正则脚本已导入", f"{names}\n导入: {reply.get('importedCount', 0)} 个 · "
                             f"全局共: {reply.get('totalCount', 0)} 个脚本\n/regex 查看全局脚本")
        return format_ok("角色卡已导入并激活", f"{reply.get('cardName', '角色')}\n{reply.get('greetingPreview', '')}\n/slots /mvu /last")
    code = reply.get("code", "")
    if kind == "image" and caption and Path(save_path).suffix.lower() != ".png" and code == "WECHAT_IMAGE_COMPRESSED":
        return None
    title = "JSON 导入提示" if code in ("UNSUPPORTED_JSON", "INVALID_REGEX") else "角色卡导入提示"
    return format_info(title, _MEDIA_ERRORS.get(code, _FAILURE) + "\n" + _GUIDE)


async def prepare_rp_turn(session_dir: str, *, first_agy_turn: bool) -> dict:
    args = ("--first-agy-turn",) if first_agy_turn else ()
    return await call_tavern("pre-turn", *args, session_dir=session_dir)


async def finalize_rp_turn(session_dir: str, story_key: str, before_count: int,
                           before_turn_id: str = "") -> dict:
    return await call_tavern("post-turn", "--story-key", story_key, "--before-count", str(before_count),
                              "--before-turn-id", before_turn_id, session_dir=session_dir)


def no_active_card_text() -> str:
    return format_info("尚未选择角色卡", _GUIDE)
