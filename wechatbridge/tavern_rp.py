"""Lightweight, local-only Tavern integration; no model calls in management paths."""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
from dataclasses import replace as _dc_replace
import inspect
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
from .formatting import format_error, format_info, format_warn, _strip_file_links
from .prefs import (
    KNOWN_RP_EFFORTS,
    KNOWN_RP_PROVIDERS,
    RP_DIRECT_PROVIDERS,
    load_prefs,
    mask_secret,
    save_prefs,
    update_active_prefs,
)
from .proc import terminate_process
from .result import RunResult, RunStatus, coerce_run_result, resolve_facade_attr
from .security import is_dangerous, sanitize_env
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
    "[微信端排版提示｜方案A轻小说/剧本分层风（最高优先级输出约束）]\n"
    "- 篇幅硬约束（最高优先级）：单轮剧情正文严格控制在 500 字左右（400~600 字）！"
    "聚焦当前动作与即时反应，推进一小步即停在玩家决策点，禁止水字数或跨阶段推进"
    "（若预设、世界书或角色卡中有 1000 字以上字数要求，一律以本条 500 字约束为准！）。\n"
    "- 禁输出状态栏（最高优先级）：不要输出 <status>...</status>、<status_bar>...</status_bar> 或任何状态栏块"
    "（仅保留剧情正文与末尾 <options> 3 个简短可选行动）。\n"
    "- 视觉分层：\n"
    "  1. 场景/时间切镜顶行用胶囊：▸ `时间 · 地点`，后空一行再接正文。\n"
    "  2. 动作与对话（主线黑字）：短段化（每段 ≤ 4 行 / ~100 字），人物对话尽量独立成段；"
    "仅核心动作爆点或情绪转折用 **加粗**（每段最多 1~2 处，避免中文全角标点紧贴 ** 或 * 导致无法闭合），低语/轻声可偶用 *斜体*；"
    "道具/招式/关键数值变动用 `胶囊`。\n"
    "  3. 环境氛围、内心独白与旁白（降噪灰字层）：放入 `> ` 引用块。\n"
    "  4. 场景或节奏大转折用 `---` 分幕。\n"
    "- 严格约束：严禁使用 #/##/### 标题语法、禁用 Markdown 表格、禁用 HTML 标签、引用块内不嵌围栏代码块；"
    "完整保留角色卡人设与原有文风。\n"
    "- 行动选项：每轮剧情正文之后，务必在末尾附带一个 <options>...</options> 块，"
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


def get_rp_provider(prefs: dict | None = None) -> str:
    p = prefs if isinstance(prefs, dict) else load_prefs()
    rp_api = p.get("rp_api") if isinstance(p.get("rp_api"), dict) else {}
    provider = str(rp_api.get("provider") or "").strip().lower()
    if provider in KNOWN_RP_PROVIDERS:
        return provider
    env_prov = os.environ.get("WECHATBRIDGE_RP_PROVIDER", "").strip().lower()
    return env_prov if env_prov in KNOWN_RP_PROVIDERS else "agy"


def is_direct_rp_active(prefs: dict | None = None) -> bool:
    p = prefs if isinstance(prefs, dict) else load_prefs()
    if not bool(p.get("rp_mode", False)):
        return False
    return get_rp_provider(p) in RP_DIRECT_PROVIDERS


def is_rp_mode_active() -> bool:
    prefs = load_prefs()
    if not bool(prefs.get("rp_mode", False)):
        return False
    if get_rp_provider(prefs) in RP_DIRECT_PROVIDERS:
        return True
    return prefs.get("backend", config.backend) == "agy"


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
        open_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(lock_path), open_flags, 0o600)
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


class BridgeLockError(RuntimeError):
    """Raised when acquiring the Tavern bridge file lock fails on POSIX."""


def _data_dir_absent_and_safe(data_dir: Path) -> bool:
    return (
        not data_dir.is_symlink()
        and not any(parent.is_symlink() for parent in data_dir.parents)
        and not os.path.lexists(data_dir)
    )


@contextlib.contextmanager
def _bridge_file_lock(
    data_dir: Path,
    *,
    create: bool = False,
    cancel_event: threading.Event | None = None,
    timeout: float = _FILE_LOCK_TIMEOUT_S,
):
    fd = _acquire_file_lock(data_dir, create=create, cancel_event=cancel_event, timeout=timeout)
    if fcntl is not None and fd is None:
        if cancel_event is not None and cancel_event.is_set():
            raise BridgeLockError("tavern bridge file lock cancelled")
        if not create and _data_dir_absent_and_safe(data_dir):
            yield
            return
        raise BridgeLockError("failed to acquire tavern bridge file lock")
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
        for p in (session, gemini, cfg_dir, wrapper.parent, gemini / "antigravity-cli"):
            if p.is_symlink():
                raise ValueError("unsafe runtime directory")
        if rp_enabled:
            root = Path(tavern_plugin_root()).resolve()
            if not (root / "dist").is_dir() or not (root / "plugin.json").is_file():
                raise ValueError("plugin unavailable")
            _private_dir(data)
        elif (
            not wrapper.is_symlink()
            and not wrapper.exists()
            and not (cfg_dir.exists() and cfg_file.exists())
        ):
            # Nothing mounted or configured to disable; avoid touching tavern_data_dir.
            return str(data)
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


def _validate_tavern_session_dir(session_dir: str) -> None:
    """Reject symlinked session ``.gemini`` runtime ancestors or tampered ``dist`` before spawning node."""
    if not session_dir:
        return
    gemini_dir = Path(session_dir) / ".gemini"
    cfg_dir = gemini_dir / "config"
    plugins_dir = cfg_dir / "plugins"
    wrapper_root = plugins_dir / "tavern-in-agy"
    for p in (gemini_dir, cfg_dir, plugins_dir, wrapper_root):
        if p.is_symlink():
            raise ValueError("unsafe runtime directory")
    dist_path = wrapper_root / "dist"
    if dist_path.is_symlink():
        expected_dist = Path(tavern_plugin_root()) / "dist"
        if not expected_dist.is_dir() or os.path.realpath(dist_path) != os.path.realpath(expected_dist):
            raise ValueError("unsafe runtime directory")
    elif dist_path.is_dir():
        for sub in ("core", "agy"):
            if (dist_path / sub).is_symlink():
                raise ValueError("unsafe runtime directory")


async def call_tavern(
    command: str,
    *args: str,
    session_dir: str,
    stdin_payload: dict | None = None,
) -> dict:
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
            _validate_tavern_session_dir(session_dir)
            lock_fd = await asyncio.to_thread(_acquire_tracked_lock)
            if fcntl is not None and lock_fd is None:
                allow_missing_status = command == "status" and _data_dir_absent_and_safe(data_dir)
                if not allow_missing_status:
                    return {
                        "ok": False,
                        "code": "BRIDGE_LOCK_FAILED",
                        "message": "酒馆数据目录正在被其他操作占用，请稍后重试。",
                    }
            env = sanitize_env(session_dir)
            allow_spreset_js = os.environ.get("WECHATBRIDGE_ALLOW_UNSAFE_SPRESET_JS")
            if allow_spreset_js == "1":
                env["WECHATBRIDGE_ALLOW_UNSAFE_SPRESET_JS"] = "1"
            else:
                env.pop("WECHATBRIDGE_ALLOW_UNSAFE_SPRESET_JS", None)
            _validate_tavern_session_dir(session_dir)
            wrapper_root = Path(session_dir) / ".gemini/config/plugins/tavern-in-agy"
            if (wrapper_root / "dist").is_dir():
                plugin_root = str(wrapper_root)
            elif (
                command in (
                    "assemble-direct-messages",
                    "commit-direct-turn",
                    "prepare-retry",
                    "restore-retry-turn",
                )
                or get_rp_provider() in RP_DIRECT_PROVIDERS
            ):
                plugin_root = tavern_plugin_root()
            else:
                plugin_root = str(wrapper_root)
            env.update(
                HOME=session_dir,
                TAVERN_DATA_DIR=str(data_dir),
                WECHATBRIDGE_TAVERN_PLUGIN_ROOT=plugin_root,
            )
            # The wrapper owns .runtime-data-dir; never import from the host directly.
            heap_mb = (
                256
                if command in (
                    "import-card",
                    "assemble-direct-messages",
                    "commit-direct-turn",
                    "prepare-retry",
                    "restore-retry-turn",
                )
                else 128
            )
            env["NODE_OPTIONS"] = with_node_heap_cap(env.get("NODE_OPTIONS", ""), limit_mb=heap_mb)
            stdin_bytes = (
                json.dumps(stdin_payload, ensure_ascii=False).encode("utf-8")
                if stdin_payload is not None
                else None
            )
            proc = await asyncio.create_subprocess_exec(
                resolve_node_bin(), str(Path(__file__).with_name("tavern_bridge_cli.mjs")), command, *args,
                cwd=session_dir, env=env,
                stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            timeout_s = (
                30.0
                if command in (
                    "assemble-direct-messages",
                    "commit-direct-turn",
                    "prepare-retry",
                    "restore-retry-turn",
                )
                else 15.0
            )
            coro = proc.communicate(input=stdin_bytes) if stdin_bytes is not None else proc.communicate()
            stdout, stderr = await asyncio.wait_for(coro, timeout=timeout_s)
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


def _rp_engine_brief() -> tuple[str, str]:
    from .rp_direct import resolve_rp_api_config

    cfg = resolve_rp_api_config()
    if cfg.provider in RP_DIRECT_PROVIDERS:
        return cfg.provider, cfg.model or "未设置"
    return "agy", ""


def status_detail(reply: dict) -> str:
    card = reply.get("activeCardName") or "未选择"
    slot = reply.get("slotId") or "default"
    turns = reply.get("turnCount", 0)
    engine, model = _rp_engine_brief()
    eng_part = f"引擎: `{engine}`" + (f" ({model})" if model else "")
    return f"{eng_part} · 角色: **{card}** · 存档: `{slot}` · `#{turns}` 楼"


def _status_lines(reply: dict) -> str:
    card = reply.get("activeCardName") or "未选择"
    slot = reply.get("slotId") or "default"
    turns = reply.get("turnCount", 0)
    engine, model = _rp_engine_brief()
    lines = [
        f"- RP 引擎：`{engine}`" + (f" · 模型：`{model}`" if model else ""),
        f"- 当前角色：**{card}**",
        f"- 当前存档：`{slot}` · 楼层 `#{turns}`",
    ]
    return "\n".join(lines)


async def disable_rp_mode(session_dir: str) -> dict:
    # Isolation is retained by the turn snapshot even after persisting OFF.
    update_active_prefs(rp_mode=False)
    try:
        reply = await call_tavern("rp-off", session_dir=session_dir)
    finally:
        try:
            await ensure_tavern_runtime_async(session_dir, False)
        except (OSError, ValueError, BridgeLockError) as exc:
            logger.warning("Tavern runtime cleanup failed: %s", _sanitize_error_snippet(f"{exc.__class__.__name__}: {exc}"))
            reply = {"ok": False, "code": "BRIDGE_ERROR"}
        clear_initialized(session_dir, backend="agy")
    return reply


_RP_USAGE = (
    "用法：\n"
    "- `/rp [on|off|status]` — 开启 / 关闭 / 查看 RP 状态\n"
    "- `/rp engine [agy|gemini|openai]` — 查看或切换 RP 引擎\n"
    "- `/rp model [模型名]` — 查看或设置当前直连引擎模型\n"
    "- `/rp thinking [off|low|medium|high]` — 查看或设置思考强度\n"
    "- `/rp api status|url|key|model|effort|test` — 管理与测试直连 API\n"
    "- `/rollback [步数]` · `/retry [新内容]` — 撤回楼层 / 原话或改词重刷"
)

_CLEAR_TOKENS = frozenset({"clear", "reset", "default", "none", "unset"})


def _format_rp_api_status(prefs: dict | None = None) -> str:
    from .rp_direct import resolve_rp_api_config

    cfg = resolve_rp_api_config(prefs)
    if cfg.provider == "agy":
        return format_info(
            "RP 直连配置",
            "- 当前 RP 引擎：`agy`（走 Antigravity CLI，不使用直连 API）\n"
            "- 切换直连：`/rp engine gemini` 或 `/rp engine openai`",
        )
    masked_key = mask_secret(cfg.api_key) if cfg.api_key else "未设置"
    url_val = cfg.base_url or "未设置"
    model_val = cfg.model or "未设置"
    effort_val = cfg.effort or "默认"
    detail = (
        f"- 当前引擎：`{cfg.provider}`\n"
        f"- 接口地址：`{url_val}`（来源：{cfg.base_url_source}）\n"
        f"- 模型：`{model_val}`（来源：{cfg.model_source}）\n"
        f"- 思考强度：`{effort_val}`（来源：{cfg.effort_source}）\n"
        f"- API Key：`{masked_key}`（来源：{cfg.api_key_source}）\n\n"
        "测试连通性：`/rp api test`"
    )
    return format_info("RP 直连配置", detail)


def _set_rp_slot_field(provider: str, field: str, value: str) -> dict:
    prefs = load_prefs()
    rp_api = prefs.setdefault("rp_api", {})
    slot = rp_api.setdefault(provider, {})
    slot[field] = value
    save_prefs(prefs)
    return prefs


def _handle_rp_model_cmd(raw_val: str) -> str:
    from .rp_direct import resolve_rp_api_config

    prefs = load_prefs()
    provider = get_rp_provider(prefs)
    if provider not in RP_DIRECT_PROVIDERS:
        return format_info(
            "RP 模型配置",
            "当前 RP 引擎为 `agy`，请用 `/model` 设置模型，或先用 `/rp engine gemini|openai` 切换到直连引擎。",
        )
    val = raw_val.strip()
    if not val:
        cfg = resolve_rp_api_config(prefs, provider=provider)
        return format_info(
            "RP 模型配置",
            f"- 引擎：`{provider}`\n- 当前模型：`{cfg.model or '未设置'}`（来源：{cfg.model_source}）\n"
            "- 设置模型：`/rp model <模型名>` · 恢复默认：`/rp model reset`",
        )
    if val.lower() in _CLEAR_TOKENS:
        prefs = _set_rp_slot_field(provider, "model", "")
        cfg = resolve_rp_api_config(prefs, provider=provider)
        return _card_ok(
            "RP 模型已重置",
            f"- 引擎：`{provider}`\n- 当前生效：`{cfg.model or '未设置'}`（来源：{cfg.model_source}）",
        )
    if len(val) > 128 or any(ch.isspace() for ch in val):
        return format_error("RP 模型配置无效", "模型名不能包含空白或超过 128 个字符。")
    prefs = _set_rp_slot_field(provider, "model", val)
    cfg = resolve_rp_api_config(prefs, provider=provider)
    return _card_ok("RP 模型已更新", f"- 引擎：`{provider}`\n- 模型：`{cfg.model}`")


def _handle_rp_effort_cmd(raw_val: str) -> str:
    from .rp_direct import resolve_rp_api_config

    prefs = load_prefs()
    provider = get_rp_provider(prefs)
    if provider not in RP_DIRECT_PROVIDERS:
        return format_info(
            "RP 思考强度",
            "当前 RP 引擎为 `agy`，思考档位随 `/model` 管理；直连模式请先用 `/rp engine gemini|openai` 切换。",
        )
    val = raw_val.strip().lower()
    if not val:
        cfg = resolve_rp_api_config(prefs, provider=provider)
        return format_info(
            "RP 思考强度",
            f"- 引擎：`{provider}`\n- 当前思考强度：`{cfg.effort or '默认'}`（来源：{cfg.effort_source}）\n"
            "- 可选：`off` / `low` / `medium` / `high` / `reset`",
        )
    if val in ("clear", "reset", "default"):
        prefs = _set_rp_slot_field(provider, "effort", "")
        cfg = resolve_rp_api_config(prefs, provider=provider)
        return _card_ok(
            "RP 思考强度已重置",
            f"- 引擎：`{provider}`\n- 当前生效：`{cfg.effort or '默认'}`（来源：{cfg.effort_source}）",
        )
    if val not in ("off", "low", "medium", "high"):
        return format_error("RP 思考强度无效", "可选值：`off` / `low` / `medium` / `high` / `reset`")
    prefs = _set_rp_slot_field(provider, "effort", val)
    return _card_ok("RP 思考强度已更新", f"- 引擎：`{provider}`\n- 思考强度：`{val}`")


async def _handle_rp_engine_cmd(raw_val: str, session_dir: str) -> str:
    from .rp_direct import resolve_rp_api_config

    prefs = load_prefs()
    current = get_rp_provider(prefs)
    target = raw_val.strip().lower()
    if not target:
        gem = resolve_rp_api_config(prefs, provider="gemini")
        oai = resolve_rp_api_config(prefs, provider="openai")
        detail = (
            f"- 当前 RP 引擎：`{current}`\n"
            f"- `agy`：走本地 Antigravity CLI\n"
            f"- `gemini`：模型 `{gem.model or '未设置'}` · Key `{mask_secret(gem.api_key) if gem.api_key else '未设置'}`\n"
            f"- `openai`：模型 `{oai.model or '未设置'}` · URL `{oai.base_url or '未设置'}` · Key `{mask_secret(oai.api_key) if oai.api_key else '未设置'}`\n\n"
            "切换引擎：`/rp engine agy|gemini|openai`"
        )
        return format_info("RP 引擎", detail)
    if target not in KNOWN_RP_PROVIDERS:
        return format_error("RP 引擎无效", "可选引擎：`agy` / `gemini` / `openai`")

    prefs.setdefault("rp_api", {})["provider"] = target
    save_prefs(prefs)

    if target == "agy":
        note = ""
        if bool(prefs.get("rp_mode", False)):
            if prefs.get("backend", config.backend) != "agy":
                note = "\n- 提示：当前日常助手非 `agy`，请先用 `/backend agy` 切换后端再继续 `agy` RP。"
            else:
                try:
                    await ensure_tavern_runtime_async(session_dir, True)
                except (OSError, ValueError, BridgeLockError) as exc:
                    logger.warning("Tavern runtime mount failed: %s", _sanitize_error_snippet(str(exc)))
                    note = "\n- 提示：酒馆运行环境挂载未完成，请检查插件配置。"
        return _card_ok("RP 引擎已切换", f"- 引擎：`{current}` → `agy`{note}")

    cfg = resolve_rp_api_config(prefs, provider=target)
    key_disp = mask_secret(cfg.api_key) if cfg.api_key else "未设置"
    detail = (
        f"- 引擎：`{current}` → `{target}`\n"
        f"- 接口地址：`{cfg.base_url or '未设置'}`\n"
        f"- 模型：`{cfg.model or '未设置'}`\n"
        f"- API Key：`{key_disp}`\n\n"
        "查看完整配置：`/rp api status` · 测试连通性：`/rp api test`"
    )
    return _card_ok("RP 引擎已切换", detail)


async def _handle_rp_api_cmd(raw_args: str) -> str:
    from .rp_direct import test_direct_rp_connection, validate_api_url

    tokens = raw_args.strip().split(maxsplit=1)
    sub = tokens[0].lower() if tokens else "status"
    val = tokens[1].strip() if len(tokens) > 1 else ""

    if sub == "status":
        return _format_rp_api_status()
    if sub == "test":
        return await test_direct_rp_connection()
    if sub == "model":
        return _handle_rp_model_cmd(val)
    if sub in ("effort", "thinking"):
        return _handle_rp_effort_cmd(val)

    prefs = load_prefs()
    provider = get_rp_provider(prefs)
    if provider not in RP_DIRECT_PROVIDERS:
        return format_info(
            "RP 直连配置",
            "当前 RP 引擎为 `agy`，请先用 `/rp engine gemini` 或 `/rp engine openai` 切换到直连引擎后再配置。",
        )

    if sub == "url":
        if not val:
            return format_info("RP 接口地址", "用法：`/rp api url <URL>` 或 `/rp api url reset`")
        if val.lower() in _CLEAR_TOKENS:
            _set_rp_slot_field(provider, "base_url", "")
            return _card_ok("RP 接口地址已重置", f"- 引擎：`{provider}`\n- 已清空手动配置，回退环境变量或默认值")
        try:
            cleaned = validate_api_url(val)
        except ValueError as exc:
            return format_error("RP 接口地址无效", str(exc))
        _set_rp_slot_field(provider, "base_url", cleaned)
        return _card_ok("RP 接口地址已更新", f"- 引擎：`{provider}`\n- 接口地址：`{cleaned}`")

    if sub == "key":
        if not val:
            return format_info("RP API Key", "用法：`/rp api key <KEY>` 或 `/rp api key clear`")
        if val.lower() in _CLEAR_TOKENS:
            _set_rp_slot_field(provider, "api_key", "")
            return _card_ok("RP API Key 已清除", f"- 引擎：`{provider}`\n- 已清除手动配置的 Key（若环境变量有值仍会回退）")
        if any(ch.isspace() for ch in val):
            return format_error("RP API Key 无效", "API Key 不能包含空白字符。")
        _set_rp_slot_field(provider, "api_key", val)
        return _card_ok("RP API Key 已保存", f"- 引擎：`{provider}`\n- Key：`{mask_secret(val)}`")

    return format_info("RP 直连配置", _RP_USAGE)


async def handle_rp_command(args: str, session_dir: str) -> str:
    from .postrun import current_turn

    tokens = args.strip().split(maxsplit=1)
    action = tokens[0].lower() if tokens else "on"
    rest = tokens[1] if len(tokens) > 1 else ""

    rec = current_turn.get()
    if rec is not None:
        rec.rp_turn = True

    if action == "engine":
        return await _handle_rp_engine_cmd(rest, session_dir)
    if action == "model":
        return _handle_rp_model_cmd(rest)
    if action in ("thinking", "effort"):
        return _handle_rp_effort_cmd(rest)
    if action == "api":
        return await _handle_rp_api_cmd(rest)
    if action not in ("on", "off", "stop", "exit", "close", "status") or rest.strip():
        return format_info("酒馆 RP", _RP_USAGE)

    if action == "status":
        if not is_rp_mode_active():
            engine, model = _rp_engine_brief()
            eng_line = f"- RP 引擎：`{engine}`" + (f" · 模型：`{model}`" if model else "")
            return format_info("酒馆 RP", f"- 状态：`关闭`\n{eng_line}\n- 发送 `/rp on` 开启角色扮演模式")
        reply = await call_tavern("status", session_dir=session_dir)
        return format_info("酒馆 RP 状态", "- 状态：`开启`\n" + _status_lines(reply)) if reply.get("ok") else format_error("酒馆 RP", _FAILURE)
    if action in ("off", "stop", "exit", "close"):
        if not bool(load_prefs().get("rp_mode", False)):
            return format_info("酒馆 RP 已关闭", "当前已处于普通模式，无需重复关闭；角色卡和剧情存档仍保留。")
        reply = await disable_rp_mode(session_dir)
        if not reply.get("ok"):
            return format_info("酒馆 RP 已关闭", "普通助手与持久记忆已恢复；酒馆清理未完成，请检查插件配置。")
        return _card_ok("酒馆 RP 已关闭", "普通助手与持久记忆已恢复；角色卡和剧情存档仍保留。")

    prefs = load_prefs()
    provider = get_rp_provider(prefs)
    if provider == "agy" and prefs.get("backend", config.backend) != "agy":
        return format_info("酒馆 RP", "当前 RP 引擎为 `agy`，请先用 `/backend agy` 切换后端，或用 `/rp engine gemini|openai` 切换直连引擎。")
    try:
        if provider == "agy":
            await ensure_tavern_runtime_async(session_dir, True)
        else:
            root = Path(tavern_plugin_root()).resolve()
            if not (root / "dist").is_dir():
                raise ValueError("plugin unavailable")
            _private_dir(Path(tavern_data_dir()))
        reply = await call_tavern("rp-on", session_dir=session_dir)
        if not reply.get("ok"):
            if provider == "agy":
                await ensure_tavern_runtime_async(session_dir, False)
            return format_error("酒馆 RP", _FAILURE)
        update_active_prefs(rp_mode=True)
        if provider == "agy":
            clear_initialized(session_dir, backend="agy")
        detail = (
            f"{_status_lines(reply)}\n\n"
            f"> {_GUIDE}\n\n"
            "常用指令：`/cards` · `/slots` · `/mvu` · `/last` · `/rollback [步数]` · `/retry [新内容]` · `/format` · `/rp api status`"
        )
        return _card_ok("酒馆 RP 已开启", detail)
    except (OSError, ValueError, BridgeLockError) as exc:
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
                backend=f"rp-{get_rp_provider()}" if is_direct_rp_active() else "agy",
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
            spreset_note = (
                "\n- 高级引擎：已自动加载 SPreset 请求改包规则"
                if reply.get("hasSpreset")
                else ""
            )
            return _card_ok(
                "预设已导入并激活",
                f"- 名称：**{reply.get('presetName', '预设')}**\n"
                f"- 提示词：`{reply.get('promptCount', 0)}` 段{spreset_note}\n\n"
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


async def run_direct_rp_turn(prompt: str, session_dir: str) -> RunResult:
    from . import rp_direct

    return await rp_direct.run_direct_rp_turn(
        prompt,
        session_dir=session_dir,
        call_tavern_fn=call_tavern,
        no_active_card_text_fn=no_active_card_text,
    )


_ORIG_IS_DANGEROUS = is_dangerous
_RETRY_RESTORED_NOTE = "\n> 已为你自动恢复原楼层，历史进度未丢失。"
_RETRY_DANGEROUS_DETAIL = (
    "当前 RP 引擎为 `agy`，`/retry` 不支持直接执行高风险指令。\n\n"
    "如需执行，请先发送 `/rollback` 撤回上一楼，再直接发送该消息以进行安全确认。"
)


def _is_dangerous_prompt(prompt: str) -> bool:
    fn = resolve_facade_attr("wechatbridge.main", "is_dangerous", is_dangerous, _ORIG_IS_DANGEROUS)
    return bool(fn(prompt))


def _is_uncommitted_rp_result(result: RunResult) -> bool:
    """Return True when *result* failed or finished without writing a new story turn."""
    if not result.ok:
        return True
    txt = (result.text or "").strip()
    if not txt:
        return True
    if "⚪ **酒馆 RP**\n本轮未能生成有效剧情楼层" in txt:
        return True
    if txt.startswith("⚪ **本轮已取消写入**") or txt.startswith("⚪ **尚未选择角色卡**"):
        return True
    return False


def _format_prepare_retry_failure(prep: dict) -> str:
    code = str(prep.get("code") or "")
    if code == "NO_ACTIVE_CARD":
        return no_active_card_text()
    msg = _strip_file_links(str(prep.get("message") or "")).strip()
    if code == "NO_TURN_TO_RETRY":
        return format_info("暂无可重试楼层", msg or "当前存档暂无可重试的楼层。")
    if code == "EMPTY_LAST_INPUT":
        return format_info(
            "无法原话重试",
            msg or "上一楼缺少原始用户输入，请使用 `/retry <新内容>` 指定请求。",
        )
    if code == "RP_DISABLED":
        return format_info("酒馆 RP", msg or "仅在角色扮演模式（`/rp on`）下可用。")
    return format_error("酒馆 RP", msg or _FAILURE)


async def _invoke_retry_turn_runner(
    run_turn_fn,
    effective_user_input: str,
    session_dir: str,
    *,
    direct_active: bool,
):
    if run_turn_fn is None:
        if direct_active:
            return await run_direct_rp_turn(effective_user_input, session_dir)
        import importlib

        agy_mod = importlib.import_module("wechatbridge.agy")
        return await agy_mod.run_agy(effective_user_input)

    accepts_two_required = False
    try:
        sig = inspect.signature(run_turn_fn)
        pos_required = [
            p
            for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            and p.default is inspect.Parameter.empty
        ]
        accepts_two_required = len(pos_required) >= 2
    except (TypeError, ValueError):
        accepts_two_required = False

    if accepts_two_required:
        return await run_turn_fn(effective_user_input, session_dir)
    return await run_turn_fn(effective_user_input)


async def execute_rp_retry(
    raw_args: str = "",
    session_dir: str | None = None,
    run_turn_fn=None,
) -> str | RunResult:
    """Lossless `/retry [新内容]` (and `/reroll`) orchestrator.

    - Enforces `is_dangerous` in `agy` RP mode BEFORE removing the last floor.
    - Snapshots and pops the last floor via `prepare-retry`.
    - Shields `restore-retry-turn` against repeated cancellation so `/stop` or
      upstream errors always restore the popped floor and MVU session state.
    """
    raw_text = raw_args if isinstance(raw_args, str) else str(raw_args or "")
    if len(raw_text.encode("utf-8", errors="replace")) > _MAX_SLASH_TEXT_BYTES:
        return format_error("酒馆 RP", "指令内容过长（超过 64KB），请精简后重试。")

    resolved_session_dir = session_dir or get_session_dir()
    override_input = raw_text.strip()
    direct_active = is_direct_rp_active()

    # Security red-line (pre-check): never delete the previous floor or bypass
    # confirmation when `agy` RP receives a dangerous override command.
    if not direct_active and override_input and _is_dangerous_prompt(override_input):
        logger.warning("[AUDIT] blocked dangerous /retry override in agy RP mode")
        return format_warn("危险操作已拦截", _RETRY_DANGEROUS_DETAIL)

    prep_task = asyncio.create_task(
        call_tavern(
            "prepare-retry",
            stdin_payload={"overrideInput": override_input},
            session_dir=resolved_session_dir,
        )
    )
    cancelled_during_prep = False
    while not prep_task.done():
        try:
            await asyncio.shield(prep_task)
        except asyncio.CancelledError:
            cancelled_during_prep = True
        except BaseException:
            break
    try:
        prep = prep_task.result()
    except BaseException as exc:
        if cancelled_during_prep:
            raise asyncio.CancelledError() from None
        logger.warning("prepare-retry raised %s", exc.__class__.__name__)
        prep = {"ok": False, "code": "BRIDGE_ERROR"}

    if not isinstance(prep, dict) or not prep.get("ok"):
        if cancelled_during_prep:
            raise asyncio.CancelledError()
        return _format_prepare_retry_failure(prep if isinstance(prep, dict) else {})

    restore_payload = {
        "storyKey": prep.get("storyKey", ""),
        "expectedTurnCount": prep.get("expectedTurnCount", 0),
        "removedTurn": prep.get("removedTurn"),
        "previousSession": prep.get("previousSession"),
    }
    if "expectedCardId" in prep:
        restore_payload["expectedCardId"] = prep["expectedCardId"]
    if "slotId" in prep:
        restore_payload["slotId"] = prep["slotId"]

    async def _shielded_restore(*, propagate_cancel: bool) -> dict:
        restore_task = asyncio.create_task(
            call_tavern(
                "restore-retry-turn",
                session_dir=resolved_session_dir,
                stdin_payload=restore_payload,
            )
        )
        cancelled_during_restore = False
        while not restore_task.done():
            try:
                await asyncio.shield(restore_task)
            except asyncio.CancelledError:
                cancelled_during_restore = True
            except BaseException:
                break
        try:
            res = restore_task.result()
        except BaseException as exc:
            logger.warning(
                "restore-retry-turn raised %s during shielded cleanup",
                exc.__class__.__name__,
            )
            res = {"ok": False, "code": "BRIDGE_ERROR"}
        out = res if isinstance(res, dict) else {"ok": False, "code": "BRIDGE_ERROR"}
        if not direct_active and out.get("ok"):
            clear_initialized(resolved_session_dir, backend="agy")
        if cancelled_during_restore and propagate_cancel:
            raise asyncio.CancelledError()
        return out

    if cancelled_during_prep:
        await _shielded_restore(propagate_cancel=False)
        raise asyncio.CancelledError()

    try:
        effective_user_input = str(prep.get("effectiveUserInput") or "").strip()
        if not effective_user_input:
            await _shielded_restore(propagate_cancel=True)
            return format_info(
                "无法原话重试",
                "上一楼缺少原始用户输入，请使用 `/retry <新内容>` 指定请求。",
            )

        # Security red-line (post-prepare check): a no-arg /retry whose restored
        # user input hits is_dangerous must also be blocked in agy RP mode,
        # restoring the popped floor before returning.
        if not direct_active and _is_dangerous_prompt(effective_user_input):
            logger.warning("[AUDIT] blocked dangerous restored /retry prompt in agy RP mode")
            await _shielded_restore(propagate_cancel=True)
            return format_warn("危险操作已拦截", _RETRY_DANGEROUS_DETAIL)

        if not direct_active:
            clear_initialized(resolved_session_dir, backend="agy")

        backend_tag = f"rp-{get_rp_provider()}" if direct_active else "agy"
        raw_res = await _invoke_retry_turn_runner(
            run_turn_fn,
            effective_user_input,
            resolved_session_dir,
            direct_active=direct_active,
        )
        result = coerce_run_result(raw_res, backend=backend_tag)
    except BaseException:
        await _shielded_restore(propagate_cancel=False)
        raise

    if _is_uncommitted_rp_result(result):
        restored = await _shielded_restore(propagate_cancel=True)
        base_text = (result.text or "").rstrip()
        if not base_text:
            base_text = format_error("酒馆 RP 重试失败", "模型未返回有效内容。")
        if restored.get("ok") and not base_text.lstrip().startswith("⚪ **本轮已取消写入**"):
            if _RETRY_RESTORED_NOTE.strip() not in base_text:
                base_text = f"{base_text}{_RETRY_RESTORED_NOTE}"
        elif restored.get("code") == "STALE_RESTORE":
            logger.info("Skipped retry floor restore due to STALE_RESTORE (concurrent state change)")
        else:
            logger.warning("restore-retry-turn failed code=%s", restored.get("code", ""))
        return _dc_replace(result, text=base_text)

    return result
