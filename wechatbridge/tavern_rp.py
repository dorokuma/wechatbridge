"""Lightweight, local-only Tavern integration; no model calls in management paths."""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import os
import re
import shutil
import stat
import tempfile
import threading
import time
import weakref
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None

from .config import config
from .formatting import format_error, format_info, _strip_file_links
from .prefs import load_prefs, update_active_prefs
from .proc import terminate_process
from .result import RunResult, RunStatus
from .workspace import get_session_dir, clear_initialized

logger = logging.getLogger("wechatbridge.tavern_rp")

PLUGIN_ITEMS = (
    "plugin.json", "hooks.json", "mcp_config.json", "package.json",
    "node_modules", "dist", "agents", "skills", "assets",
)
RP_SLASH_COMMANDS = frozenset({
    "/cards", "/card", "/slots", "/slot", "/mvu", "/state", "/last",
    "/rollback", "/format", "/ping", "/presets", "/preset", "/lorebooks", "/lorebook", "/regex",
})
_MAX_PNG_BYTES = 10 * 1024 * 1024
_MAX_JSON_BYTES = 5 * 1024 * 1024
_MAX_SLASH_TEXT_BYTES = 64 * 1024
_SHIM_MARKERS = ("/mise/shims/", "/.nvm/", "/.asdf/shims/", "/.volta/bin/", "/shims/node")
_SHIM_BASENAMES = frozenset({"mise", "rtx", "asdf", "volta-shim", "anyenv"})
_FILE_LOCK_TIMEOUT_S = 20.0
_FILE_LOCK_POLL_S = 0.02
_RUNTIME_THREAD_LOCK = threading.RLock()
_ASYNC_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()

_GUIDE = "请用微信「＋ → 文件」发送原版 `.png` 或 `.json` 角色卡，再用 `/cards` 或 `/card` 选择角色。"
WECHAT_RP_LAYOUT_GUIDE = (
    "[微信端排版提示｜方案A轻小说/剧本分层风（仅优化展示，不改角色卡规则）]\n"
    "- 篇幅控制：单轮剧情正文控制在 1200~1800 字左右，饱满不敷衍，稳稳装进单个微信 2000 字气泡内。\n"
    "- 视觉分层：\n"
    "  1. 场景/时间切镜顶行用胶囊：▸ `时间 · 地点`，后空一行再接正文。\n"
    "  2. 动作与对话（主线黑字）：短段化（每段 ≤ 4 行 / ~120 字），人物对话尽量独立成段；"
    "仅核心动作爆点或情绪转折用 **加粗**（每段最多 1~2 处，避免中文全角标点紧贴 ** 或 * 导致无法闭合），低语/轻声可偶用 *斜体*；"
    "道具/招式/关键数值变动用 `胶囊`。\n"
    "  3. 环境氛围、内心独白与旁白（降噪灰字层）：放入 `> ` 引用块。\n"
    "  4. 场景或节奏大转折用 `---` 分幕。\n"
    "- 严格约束：严禁使用 #/##/### 标题语法、禁用 Markdown 表格、禁用 HTML 标签、引用块内不嵌围栏代码块；"
    "完整保留角色卡原有文风与 <status> 等自定义标签输出格式，但 <status> 字段尽量精炼，减少冗长括号解释与重复废话。\n"
    "- 行动选项：每轮剧情与 <status> 之后，务必在末尾附带一个 <options>...</options> 块，"
    "给出 3 个不同方向的简短具体可选行动（每条 ≤ 28 字，格式 `1. [标签]：具体行动`，标签 2~4 字），"
    "供用户直接回复数字 1/2/3 或自由输入。\n"
    "- 排版示范：\n"
    "▸ `深秋清晨 · 橡木镇酒馆`\n"
    "> 炉火劈啪作响，松木与麦芽酒的暖意混在晨雾里，门外的霜还没化透。\n"
    "她推开木门，随手把 `半旧皮甲` 扣紧，目光**骤然停在**柜台后的黑匣上。\n"
    "“老板，这东西你从哪儿收来的？”\n"
    "> *看来昨晚那场风波，比预想中来得更快。*\n"
    "<options>\n"
    "1. [追问]：按住柜台逼问老板黑匣来历\n"
    "2. [试探]：装作闲聊套出卖家的去向\n"
    "3. [观察]：先退到角落留意酒馆里的生面孔\n"
    "</options>"
)
_FAILURE = "酒馆操作未完成，请检查插件配置后重试。"
_MEDIA_ERRORS = {
    "WECHAT_IMAGE_COMPRESSED": "微信发图会压缩图片并丢失角色卡元数据。",
    "WECHAT_PNG_STRIPPED": "这张图片没有角色卡元数据，可能已被微信清除。",
    "PNG_NO_CARD_METADATA": "PNG 文件不含角色卡元数据。",
    "INVALID_CARD": "这不是有效的角色卡，请发送包含角色设定的 PNG / JSON 文件。",
    "INVALID_JSON": "JSON 文件格式无效，请发送原版角色卡。",
    "INVALID_PRESET": "预设 JSON 格式无效，请发送有效的 SillyTavern 预设文件。",
    "INVALID_LOREBOOK": "世界书 JSON 格式无效，请发送有效的 SillyTavern 世界书文件。",
    "UNSUPPORTED_JSON": "未能识别为角色卡、预设、世界书或正则脚本，暂不支持导入第三方 ST 插件配置。",
    "INVALID_REGEX": "正则脚本为空或格式无效，未导入任何脚本。",
    "FILE_TOO_LARGE_PNG": "PNG 文件过大（上限 10MB），请压缩尺寸或导出精简角色卡后重试。",
    "FILE_TOO_LARGE_JSON": "JSON 文件过大（上限 5MB），请精简后重试。",
}


def _card_ok(title: str, detail: str = "") -> str:
    """Style-B green card preserving Markdown lists / blockquotes in *detail*."""
    return format_error(title, detail, emoji="🟢", quote_detail=False)


def _quote_block(text: str) -> str:
    cleaned = re.sub(r"```[^\n]*\n?", "", (text or "").replace("\r\n", "\n")).strip()
    if not cleaned:
        return ""
    return "\n".join(f"> {line}" if line.strip() else ">" for line in cleaned.split("\n"))


def is_rp_mode_active() -> bool:
    prefs = load_prefs()
    return bool(prefs.get("rp_mode", False)) and prefs.get("backend", config.backend) == "agy"


def tavern_data_dir() -> str:
    return os.path.abspath(os.environ.get("WECHATBRIDGE_TAVERN_DATA_DIR") or
                           os.path.join(config.instance_path("data"), "tavern_data"))


def tavern_plugin_root() -> str:
    explicit = os.environ.get("WECHATBRIDGE_TAVERN_PLUGIN_ROOT")
    if explicit:
        return explicit
    host_home = os.environ.get("WECHATBRIDGE_HOST_HOME") or str(Path.home())
    return str(Path(host_home) / ".gemini" / "config" / "plugins" / "tavern-in-agy")


def _is_shim_node(path_str: str) -> bool:
    candidates = [path_str]
    try:
        if os.path.islink(path_str):
            candidates.append(os.readlink(path_str))
    except OSError:
        pass
    real = os.path.realpath(path_str)
    candidates.append(real)
    if os.path.basename(real) in _SHIM_BASENAMES:
        return True
    return any(marker in item for item in candidates for marker in _SHIM_MARKERS)


def resolve_node_bin() -> str:
    explicit = os.environ.get("WECHATBRIDGE_NODE_BIN")
    if explicit:
        return explicit
    found = shutil.which("node")
    if found and not _is_shim_node(found):
        return found
    for candidate in ("/usr/local/bin/node", "/usr/bin/node", "/opt/homebrew/bin/node"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK) and not _is_shim_node(candidate):
            return candidate
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        if not directory:
            continue
        candidate = os.path.join(directory, "node")
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK) and not _is_shim_node(candidate):
            return candidate
    return found or "node"


def _get_async_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _ASYNC_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _ASYNC_LOCKS[loop] = lock
    return lock


def _acquire_file_lock(
    data_dir: Path,
    *,
    create: bool = False,
    cancel_event: threading.Event | None = None,
    timeout: float = _FILE_LOCK_TIMEOUT_S,
) -> int | None:
    if fcntl is None:
        return None
    if cancel_event is not None and cancel_event.is_set():
        return None
    if data_dir.is_symlink() or any(parent.is_symlink() for parent in data_dir.parents):
        return None
    if not data_dir.exists():
        if not create:
            return None
        try:
            _private_dir(data_dir)
        except (OSError, ValueError):
            return None
    if not data_dir.is_dir():
        return None
    lock_path = data_dir / ".bridge.lock"
    if lock_path.is_symlink():
        return None
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        return None
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        if cancel_event is not None and cancel_event.is_set():
            try:
                os.close(fd)
            except OSError:
                pass
            return None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if time.monotonic() >= deadline:
                logger.warning("Timed out waiting for tavern bridge file lock after %.1fs", timeout)
                try:
                    os.close(fd)
                except OSError:
                    pass
                return None
            if cancel_event is not None:
                if cancel_event.wait(_FILE_LOCK_POLL_S):
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    return None
            else:
                time.sleep(_FILE_LOCK_POLL_S)
            continue
        except OSError:
            try:
                os.close(fd)
            except OSError:
                pass
            return None
        if cancel_event is not None and cancel_event.is_set():
            _release_file_lock(fd)
            return None
        return fd


def _release_file_lock(fd: int | None) -> None:
    if fd is None:
        return
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


@contextlib.contextmanager
def _bridge_file_lock(
    data_dir: Path,
    *,
    create: bool = False,
    cancel_event: threading.Event | None = None,
    timeout: float = _FILE_LOCK_TIMEOUT_S,
):
    fd = _acquire_file_lock(data_dir, create=create, cancel_event=cancel_event, timeout=timeout)
    try:
        yield
    finally:
        _release_file_lock(fd)


def _sanitize_error_snippet(raw: bytes | str, limit: int = 240) -> str:
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    text = re.sub(r"/bot[^/\s?]+", "/bot***", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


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


def _ensure_tavern_runtime_impl(
    session_dir: str,
    rp_enabled: bool,
    *,
    cancel_event: threading.Event | None = None,
) -> str:
    """Mount only shallow links; never traverse/delete the host plugin tree."""
    session = Path(session_dir)
    gemini = session / ".gemini"
    cfg_dir = gemini / "config"
    wrapper = cfg_dir / "plugins" / "tavern-in-agy"
    cfg_file = cfg_dir / "config.json"
    data = Path(tavern_data_dir())
    with _RUNTIME_THREAD_LOCK:
        if cancel_event is not None and cancel_event.is_set():
            return str(data)
        # Validate existing ancestors even when disabling.
        for p in (session, gemini, cfg_dir, wrapper.parent):
            if p.is_symlink():
                raise ValueError("unsafe runtime directory")
        if rp_enabled:
            root = Path(tavern_plugin_root()).resolve()
            if not (root / "dist").is_dir() or not (root / "plugin.json").is_file():
                raise ValueError("plugin unavailable")
            _private_dir(data)
        with _bridge_file_lock(data, create=False, cancel_event=cancel_event):
            if cancel_event is not None and cancel_event.is_set():
                return str(data)
            if wrapper.is_symlink():
                # A legacy whole-plugin link may be removed but never followed.
                wrapper.unlink()
            if rp_enabled:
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


def ensure_tavern_runtime(session_dir: str, rp_enabled: bool) -> str:
    """Synchronous compatibility wrapper (bounded lock timeout)."""
    return _ensure_tavern_runtime_impl(session_dir, rp_enabled)


_ORIG_ENSURE_TAVERN_RUNTIME = ensure_tavern_runtime


async def ensure_tavern_runtime_async(session_dir: str, rp_enabled: bool) -> str:
    """Offload runtime mount/unmount and file locking off the event loop."""
    if ensure_tavern_runtime is not _ORIG_ENSURE_TAVERN_RUNTIME:
        return await asyncio.to_thread(ensure_tavern_runtime, session_dir, rp_enabled)
    cancel_event = threading.Event()
    try:
        return await asyncio.to_thread(
            _ensure_tavern_runtime_impl,
            session_dir,
            rp_enabled,
            cancel_event=cancel_event,
        )
    except BaseException:
        cancel_event.set()
        raise


def with_node_heap_cap(options: str, *, limit_mb: int = 128) -> str:
    options = re.sub(r"(?:^|\s)--max[-_]old[-_]space[-_]size(?:=|\s+)\d+", "", options)
    return (options.strip() + f" --max-old-space-size={limit_mb}").strip()


async def call_tavern(command: str, *args: str, session_dir: str) -> dict:
    """One JSON reply, 15s deadline; discard all external exception/stderr detail."""
    proc = None
    data_dir = Path(tavern_data_dir())
    cancel_event = threading.Event()
    lock_state_guard = threading.Lock()
    lock_state: dict[str, object] = {"cancelled": False, "fd": None}

    def _acquire_tracked_lock() -> int | None:
        fd = _acquire_file_lock(
            data_dir,
            create=(command != "status"),
            cancel_event=cancel_event,
        )
        if fd is None:
            return None
        with lock_state_guard:
            if lock_state["cancelled"]:
                _release_file_lock(fd)
                return None
            lock_state["fd"] = fd
            return fd

    def _release_tracked_lock() -> None:
        cancel_event.set()
        with lock_state_guard:
            lock_state["cancelled"] = True
            fd = lock_state["fd"]
            lock_state["fd"] = None
        _release_file_lock(fd if isinstance(fd, int) else None)

    async with _get_async_lock():
        try:
            await asyncio.to_thread(_acquire_tracked_lock)
            env = os.environ.copy()
            env.update(HOME=session_dir, TAVERN_DATA_DIR=str(data_dir),
                       WECHATBRIDGE_TAVERN_PLUGIN_ROOT=str(Path(session_dir) / ".gemini/config/plugins/tavern-in-agy"))
            # The wrapper owns .runtime-data-dir; never import from the host directly.
            heap_mb = 256 if command == "import-card" else 128
            env["NODE_OPTIONS"] = with_node_heap_cap(env.get("NODE_OPTIONS", ""), limit_mb=heap_mb)
            proc = await asyncio.create_subprocess_exec(
                resolve_node_bin(), str(Path(__file__).with_name("tavern_bridge_cli.mjs")), command, *args,
                cwd=session_dir, env=env, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=15.0)
            try:
                reply = json.loads(stdout)
            except ValueError as exc:
                logger.warning(
                    "Tavern CLI %s invalid JSON (rc=%s, err=%s, stderr=%s)",
                    command, proc.returncode, exc.__class__.__name__, _sanitize_error_snippet(stderr),
                )
                raise
            if proc.returncode != 0 or not isinstance(reply, dict) or not isinstance(reply.get("ok"), bool):
                logger.warning(
                    "Tavern CLI %s protocol error (rc=%s, stderr=%s)",
                    command, proc.returncode, _sanitize_error_snippet(stderr),
                )
                raise ValueError("invalid protocol")
            if not reply.get("ok") and stderr:
                logger.warning(
                    "Tavern CLI %s returned error code=%s (stderr=%s)",
                    command, reply.get("code", ""), _sanitize_error_snippet(stderr),
                )
            return reply
        except asyncio.CancelledError:
            if proc is not None and proc.returncode is None:
                await terminate_process(proc, graceful=False, pgid=proc.pid)
            raise
        except Exception as exc:
            if proc is not None and proc.returncode is None:
                await terminate_process(proc, graceful=False, pgid=proc.pid)
            if not isinstance(exc, ValueError) or str(exc) != "invalid protocol":
                logger.warning("Tavern CLI %s failed: %s", command, _sanitize_error_snippet(f"{exc.__class__.__name__}: {exc}"))
            return {"ok": False, "code": "BRIDGE_ERROR", "message": _FAILURE}
        finally:
            _release_tracked_lock()


def status_detail(reply: dict) -> str:
    card = reply.get("activeCardName") or "未选择"
    slot = reply.get("slotId") or "default"
    turns = reply.get("turnCount", 0)
    return f"角色: **{card}** · 存档: `{slot}` · `#{turns}` 楼"


def _status_lines(reply: dict) -> str:
    card = reply.get("activeCardName") or "未选择"
    slot = reply.get("slotId") or "default"
    turns = reply.get("turnCount", 0)
    return f"- 当前角色：**{card}**\n- 当前存档：`{slot}` · 楼层 `#{turns}`"


async def disable_rp_mode(session_dir: str) -> dict:
    # Isolation is retained by the turn snapshot even after persisting OFF.
    update_active_prefs(rp_mode=False)
    try:
        reply = await call_tavern("rp-off", session_dir=session_dir)
    finally:
        try:
            await ensure_tavern_runtime_async(session_dir, False)
        except (OSError, ValueError) as exc:
            logger.warning("Tavern runtime cleanup failed: %s", _sanitize_error_snippet(f"{exc.__class__.__name__}: {exc}"))
            reply = {"ok": False, "code": "BRIDGE_ERROR"}
        clear_initialized(session_dir, backend="agy")
    return reply


async def handle_rp_command(args: str, session_dir: str) -> str:
    from .postrun import current_turn
    action = args.strip().lower() or "on"
    if action not in ("on", "off", "stop", "exit", "close", "status"):
        return format_info("酒馆 RP", "用法：`/rp [on|off|status]`")
    rec = current_turn.get()
    if rec is not None:
        rec.rp_turn = True
    if action == "status":
        if not is_rp_mode_active():
            return format_info("酒馆 RP", "- 状态：`关闭`\n- 发送 `/rp on` 开启角色扮演模式")
        reply = await call_tavern("status", session_dir=session_dir)
        return format_info("酒馆 RP 状态", "- 状态：`开启`\n" + _status_lines(reply)) if reply.get("ok") else format_error("酒馆 RP", _FAILURE)
    if action in ("off", "stop", "exit", "close"):
        if not bool(load_prefs().get("rp_mode", False)):
            return format_info("酒馆 RP 已关闭", "当前已处于普通模式，无需重复关闭；角色卡和剧情存档仍保留。")
        reply = await disable_rp_mode(session_dir)
        if not reply.get("ok"):
            return format_info("酒馆 RP 已关闭", "普通助手与持久记忆已恢复；酒馆清理未完成，请检查插件配置。")
        return _card_ok("酒馆 RP 已关闭", "普通助手与持久记忆已恢复；角色卡和剧情存档仍保留。")
    if load_prefs().get("backend", config.backend) != "agy":
        return format_info("酒馆 RP", "请先用 `/backend agy` 切换引擎。")
    try:
        await ensure_tavern_runtime_async(session_dir, True)
        reply = await call_tavern("rp-on", session_dir=session_dir)
        if not reply.get("ok"):
            await ensure_tavern_runtime_async(session_dir, False)
            return format_error("酒馆 RP", _FAILURE)
        update_active_prefs(rp_mode=True)
        clear_initialized(session_dir, backend="agy")
        detail = (
            f"{_status_lines(reply)}\n\n"
            f"> {_GUIDE}\n\n"
            "常用指令：`/cards` · `/slots` · `/mvu` · `/last` · `/rollback` · `/format`"
        )
        return _card_ok("酒馆 RP 已开启", detail)
    except (OSError, ValueError) as exc:
        logger.warning("Tavern RP enable failed: %s", _sanitize_error_snippet(f"{exc.__class__.__name__}: {exc}"))
        return format_error("酒馆 RP", _FAILURE)


async def handle_rp_slash_command(text: str, session_dir: str) -> str | RunResult:
    if len(text.encode("utf-8", errors="replace")) > _MAX_SLASH_TEXT_BYTES:
        return format_error("酒馆 RP", "指令内容过长（超过 64KB），请精简后重试。")
    reply = await call_tavern("slash", "--text", text, session_dir=session_dir)
    if not reply.get("ok") or not reply.get("handled"):
        return format_error("酒馆 RP", _FAILURE)
    if reply.get("resetAgySession"):
        clear_initialized(session_dir, backend="agy")
    raw_msgs = reply.get("formattedMessages")
    if isinstance(raw_msgs, list):
        msgs = [_strip_file_links(m).strip() for m in raw_msgs if isinstance(m, str) and m.strip()]
        msgs = [m for m in msgs if m]
        if len(msgs) > 1:
            return RunResult(
                text=msgs[0],
                extra_texts=tuple(msgs[1:]),
                status=RunStatus.OK,
                backend="agy",
            )
        if len(msgs) == 1:
            return msgs[0]
    reply_text = reply.get("replyText")
    if isinstance(reply_text, str) and reply_text.strip():
        return _strip_file_links(reply_text)
    return format_info("酒馆 RP", "操作已完成。")


async def try_handle_rp_media(save_path: str, *, file_name: str, kind: str,
                              caption: str, session_dir: str) -> str | None:
    suffix = Path(file_name or save_path).suffix.lower()
    if kind == "file" and suffix not in (".png", ".json"):
        return None
    try:
        size = os.path.getsize(save_path)
    except OSError:
        size = 0
    if suffix == ".json" and size > _MAX_JSON_BYTES:
        return format_info("JSON 导入提示", _MEDIA_ERRORS["FILE_TOO_LARGE_JSON"] + "\n\n" + _GUIDE)
    if (suffix == ".png" or (kind == "image" and not caption)) and size > _MAX_PNG_BYTES:
        return format_info("角色卡导入提示", _MEDIA_ERRORS["FILE_TOO_LARGE_PNG"] + "\n\n" + _GUIDE)
    reply = await call_tavern("import-card", "--file", save_path, "--name", file_name,
                              "--kind", kind, session_dir=session_dir)
    if reply.get("ok"):
        clear_initialized(session_dir, backend="agy")
        asset_type = reply.get("assetType", "card")
        if asset_type == "preset":
            return _card_ok(
                "预设已导入并激活",
                f"- 名称：**{reply.get('presetName', '预设')}**\n"
                f"- 提示词：`{reply.get('promptCount', 0)}` 段\n\n"
                "使用 `/presets` 查看 · `/preset off` 关闭",
            )
        if asset_type == "lorebook":
            return _card_ok(
                "世界书已导入并启用",
                f"- 名称：**{reply.get('lorebookName', '世界书')}**\n"
                f"- 词条：`{reply.get('entryCount', 0)}` 条 · 已启用 `{reply.get('activeCount', 0)}` 本\n\n"
                "使用 `/lorebooks` 查看 · `/lorebook <序号>` 切换启用/停用",
            )
        if asset_type == "regex":
            names = "、".join(reply.get("names", [])[:20])
            return _card_ok(
                "正则脚本已导入",
                f"- 新增：`{reply.get('importedCount', 0)}` 个 · 全局共 `{reply.get('totalCount', 0)}` 个\n"
                f"- 名称：{names or '未命名'}\n\n"
                "使用 `/regex` 查看全局脚本",
            )
        preview = _quote_block(reply.get("greetingPreview", ""))
        parts = [f"- 角色：**{reply.get('cardName', '角色')}**"]
        if preview:
            parts.append(preview)
        parts.append("常用指令：`/slots` · `/mvu` · `/last`")
        return _card_ok("角色卡已导入并激活", "\n\n".join(parts))
    code = reply.get("code", "")
    if kind == "image" and caption and Path(save_path).suffix.lower() != ".png" and code == "WECHAT_IMAGE_COMPRESSED":
        return None
    title = "JSON 导入提示" if code in ("UNSUPPORTED_JSON", "INVALID_REGEX", "INVALID_PRESET", "INVALID_LOREBOOK", "FILE_TOO_LARGE_JSON") else "角色卡导入提示"
    return format_info(title, _MEDIA_ERRORS.get(code, _FAILURE) + "\n\n" + _GUIDE)


_LAST_PRE_TURN_OPTIONS: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar(
    "tavern_last_pre_turn_options", default=()
)
_CHOICE_DIGITS_RE = re.compile(r"^[1-9]\d?$")
_CHOICE_PHRASE_RE = re.compile(
    r"^(?:(?:我)?(?:选择?|选项)\s*(?:第\s*)?|第\s*)([1-9]\d?|[一二三四五六七八九十两])\s*(?:个|项|条|种)?[。.!！]?$"
)
_CN_NUMERALS = "一二三四五六七八九十"


def _parse_choice_number(text: str) -> int | None:
    """Mirror Tavern-In-AGY story-input.ts choiceNumber()."""
    trimmed = text.strip()
    if _CHOICE_DIGITS_RE.match(trimmed):
        return int(trimmed)
    match = _CHOICE_PHRASE_RE.match(trimmed)
    if not match:
        return None
    token = match.group(1)
    if token == "两":
        return 2
    if token.isdigit():
        return int(token)
    idx = _CN_NUMERALS.find(token)
    return idx + 1 if idx >= 0 else None


def _resolve_selected_action(prompt: str, options: tuple[str, ...]) -> str:
    """Expand a standalone choice reply (e.g. '1') before layoutGuide is appended."""
    if not options:
        return prompt
    trimmed = prompt.strip()
    num = _parse_choice_number(trimmed)
    if num is None:
        return prompt
    if trimmed.isdigit() and len(options) < 2:
        return prompt
    if 1 <= num <= len(options):
        action = options[num - 1].strip()
        if action:
            return f"{trimmed}\n【已选行动】{action}"
    return prompt


def wrap_rp_prompt(prompt: str, layout_guide: str = "") -> str:
    """Append compact WeChat Markdown layout guidance to an RP prompt."""
    resolved = _resolve_selected_action(prompt, _LAST_PRE_TURN_OPTIONS.get())
    guide = (layout_guide or WECHAT_RP_LAYOUT_GUIDE).strip()
    if not guide or guide in resolved:
        return resolved
    return f"{resolved}\n\n{guide}"


async def prepare_rp_turn(session_dir: str, *, first_agy_turn: bool) -> dict:
    args = ("--first-agy-turn",) if first_agy_turn else ()
    reply = await call_tavern("pre-turn", *args, session_dir=session_dir)
    raw_opts = reply.get("latestOptions") if isinstance(reply, dict) else None
    opts = (
        tuple(o.strip() for o in raw_opts if isinstance(o, str) and o.strip())
        if isinstance(raw_opts, list)
        else ()
    )
    _LAST_PRE_TURN_OPTIONS.set(opts)
    return reply


async def finalize_rp_turn(session_dir: str, story_key: str, before_count: int,
                           before_turn_id: str = "") -> dict:
    return await call_tavern("post-turn", "--story-key", story_key, "--before-count", str(before_count),
                              "--before-turn-id", before_turn_id, session_dir=session_dir)


def no_active_card_text() -> str:
    return format_info("尚未选择角色卡", _GUIDE)
