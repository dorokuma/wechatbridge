"""
wechatbridge Update Check Module
Periodically check PyPI for new versions and notify admin users via WeChat.
"""

import asyncio
import logging
import os
from pathlib import Path
import re

_LEADING_DIGITS_RE = re.compile(r"\d+")

import httpx

from . import __version__
from .config import config
from .ilink import send_succeeded
from .formatting import format_info, format_notice

logger = logging.getLogger(__name__)

PYPI_URL = "https://pypi.org/pypi/wechatbridge-cli/json"
RELEASES_URL = "https://github.com/dorokuma/wechatbridge/releases"


# ---------------------------------------------------------------------------
# Version comparison helpers
# ---------------------------------------------------------------------------

def _parse_version(v: str) -> tuple:
    """Parse a semver string into a numeric tuple for comparison.

    Each dot-segment is parsed by taking the leading digits; non-digit
    suffixes (e.g. ``-beta``) are ignored. Missing segments default to 0.
    """
    parts = v.split(".")
    result = []
    for seg in parts:
        m = _LEADING_DIGITS_RE.match(seg)
        result.append(int(m.group()) if m else 0)
    return tuple(result)


def is_newer(latest: str, current: str = __version__) -> bool:
    """Return True if ``latest`` is a higher version than ``current``."""
    return _parse_version(latest) > _parse_version(current)


# ---------------------------------------------------------------------------
# Module-level state
# ---------------------------------------------------------------------------

latest_version: str | None = None
# Single-user private BOT: at most one update notice per process lifetime,
# regardless of which wxid is currently sending (there is only one owner).
_notified_update: bool = False


# ---------------------------------------------------------------------------
# Network operations
# ---------------------------------------------------------------------------

async def fetch_latest_version() -> str | None:
    """Query PyPI JSON API for the latest published version.

    Returns version string on success, ``None`` on any failure.
    """
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(PYPI_URL)
            resp.raise_for_status()
            data = resp.json()
            version: str = data["info"]["version"]
            logger.debug("PyPI latest version: %s", version)
            return version
    except Exception as e:
        logger.debug("Failed to fetch latest version from PyPI: %s", e)
        return None


# ---------------------------------------------------------------------------
# Background loop
# ---------------------------------------------------------------------------

async def update_check_loop() -> None:
    """Background task: check PyPI immediately, then every ``update_check_interval`` seconds.

    Never raises; all exceptions are caught and logged.
    """
    global latest_version

    while True:
        try:
            version = await fetch_latest_version()
            if version is not None:
                if latest_version is None or is_newer(version, latest_version):
                    latest_version = version
                    if is_newer(version):
                        logger.warning(
                            "发现新版本: 当前 %s → 最新 %s。"
                            "更新: `pipx upgrade wechatbridge-cli` | %s",
                            __version__, version, RELEASES_URL,
                        )
                elif version == latest_version:
                    pass  # same version, no action
            # else: fetch failed, will retry next cycle
        except Exception as e:
            logger.exception("update_check_loop 未知异常: %s", e)

        await asyncio.sleep(config.update_check_interval)


# ---------------------------------------------------------------------------
# Query helpers (used by /version)
# ---------------------------------------------------------------------------

def update_available() -> bool:
    """Return True if a newer version has been detected."""
    if latest_version is None:
        return False
    return is_newer(latest_version)


def format_update_hint() -> str:
    """Return a formatted update hint string, or empty string if no update.

    Designed to be appended to ``/version`` replies.
    """
    if not update_available():
        return ""
    return (
        "\n\n"
        + format_notice(
            "发现新版本",
            f"`{latest_version}` 已发布，更新：`pipx upgrade wechatbridge-cli`",
        )
    )


# ---------------------------------------------------------------------------
# Admin notification
# ---------------------------------------------------------------------------

def _is_valid_user_service_unit_name(name: str) -> bool:
    """Return True for runnable wechatbridge user service units (excluding bare @.service and snapshot/backup units)."""
    lower = name.lower()
    if not (lower.startswith("wechatbridge") and lower.endswith(".service")):
        return False
    if lower.endswith("@.service"):
        return False
    return "snapshot" not in lower and "memory-backup" not in lower


def _classify_cgroup_service_mode(content: str) -> bool | None:
    """Return True for user .service leaf, False for system .service leaf, None for .scope/other."""
    for raw_line in content.splitlines():
        parts = raw_line.split(":", 2)
        if len(parts) == 3 and parts[1] not in ("", "name=systemd"):
            continue
        cg = parts[2].strip() if len(parts) == 3 else raw_line.strip()
        leaf = cg.rsplit("/", 1)[-1].strip()
        if "/user.slice/" in cg and leaf.endswith(".service") and not leaf.startswith("user@"):
            return True
        if "/system.slice/" in cg and leaf.endswith(".service"):
            return False
    return None


def _is_user_systemd_service(cgroup_path: str = "/proc/self/cgroup") -> bool:
    """Return True when running inside or configured for a user-level systemd unit."""
    try:
        content = Path(cgroup_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        content = ""

    cg_mode = _classify_cgroup_service_mode(content)
    if cg_mode is not None:
        return cg_mode

    euid = os.geteuid() if hasattr(os, "geteuid") else 0
    if euid == 0:
        return False

    xdg_cfg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base_cfg = Path(xdg_cfg) if xdg_cfg else (Path.home() / ".config")
    unit_dir = base_cfg / "systemd" / "user"
    for scan_dir in (unit_dir, unit_dir / "default.target.wants"):
        try:
            if any(_is_valid_user_service_unit_name(p.name) for p in scan_dir.glob("wechatbridge*.service")):
                return True
        except OSError:
            continue
    return False


async def maybe_notify_admin(send, from_user: str = "") -> None:
    """If an update is available, notify the (single) owner once per process.

    ``send`` is the caller's text-send coroutine (``main.send_to_user`` in
    production): update_check stays free of iLink addressing so every user-facing
    send goes through the single reply helper (latest context_token + outbox).

    ``from_user`` is kept for call-site / audit compatibility only — the BOT is
    absolutely single-user, so the sole sender is the owner and no whitelist /
    admin check applies. ``_notified_update`` gates one notice per process.
    On send failure it is reset so the next message retries.

    All network/send exceptions are caught and logged.
    """
    global _notified_update
    if not update_available():
        return
    if _notified_update:
        return

    # Mark as notified immediately to prevent concurrent duplicates
    _notified_update = True

    restart_cmd = (
        "systemctl --user restart wechatbridge"
        if _is_user_systemd_service()
        else "sudo systemctl restart wechatbridge"
    )
    text = format_info(
        "wechatbridge 有新版本",
        f"当前 `{__version__}` → 最新 `{latest_version}`\n\n"
        f"更新方法：\n"
        f"`pipx upgrade wechatbridge-cli && {restart_cmd}`\n\n"
        f"更新内容：{RELEASES_URL}",
    )

    try:
        result = await send(text)
        if send_succeeded(result):
            logger.info("已向主人发送版本更新通知")
        else:
            logger.warning("向主人发送版本更新通知失败")
            _notified_update = False
    except Exception as e:
        logger.warning("向主人发送版本更新通知异常: %s", e)
        _notified_update = False
