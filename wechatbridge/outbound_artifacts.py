"""Outbound artifact safety gate (L5, Commit 4).

Migrated verbatim from ``main.send_artifacts_back``.  All cross-cutting
dependencies that tests monkeypatch on ``wechatbridge.main`` (``config``,
``get_session_dir``, ``_get_backend``, ``send_to_user``,
``send_media_to_user``) are resolved through :func:`resolve_facade_attr` on
every call, so a whole-module ``mock.patch("wechatbridge.main.config")`` (F11)
and per-attribute patches keep working exactly as before.
"""

from __future__ import annotations

import asyncio
import logging
import os
import stat
import sys

from .config import config
from .formatting import (
    format_artifact_send_failure_notice,
    format_oversized_artifact_notice,
)
from .ilink import SendResult, send_succeeded
from .outbox import send_media_to_user as _orig_send_media_to_user
from .outbox import send_to_user as _orig_send_to_user
from .result import resolve_facade_attr
from .runner_common import (
    MAX_ADD_DIRS,
    _live_key_in_path_names,
    _redact_live_key,
    is_sensitive_artifact_path,
    load_prefs,
    path_is_under,
    validate_add_dir,
)
from .workspace import get_session_dir as _orig_get_session_dir

logger = logging.getLogger("wechatbridge")

MAX_OUTBOUND_ARTIFACTS_PER_TURN = 10

_ORIG_CONFIG = config


def _facade(name: str, orig):
    """Resolve a symbol possibly patched on ``wechatbridge.main``."""
    return resolve_facade_attr("wechatbridge.main", name, orig, orig)


def _get_backend_from_main():
    """``_get_backend`` lives in ``main``; look it up at call time."""
    mod = sys.modules.get("wechatbridge.main")
    getter = getattr(mod, "_get_backend", None) if mod is not None else None
    if getter is None:
        from .prefs import load_prefs
        return (load_prefs().get("backend") or config.backend)
    return getter()


async def send_artifacts_back(client, from_user, context_token, artifacts) -> None:
    """Filter artifacts: only send back safe regular files under per-user session dir.

    For agy/codex: artifacts under session_dir (plus validated --add-dir roots).
    For grok/dsh/pig: artifacts under session_dir. Bridge-internal credentials,
    session state, persona files, and multi-hardlink files are always rejected
    even when located inside an allowed root.
    """
    cfg = _facade("config", _ORIG_CONFIG)
    get_session_dir_fn = _facade("get_session_dir", _orig_get_session_dir)
    send_to_user = _facade("send_to_user", _orig_send_to_user)
    send_media_to_user = _facade("send_media_to_user", _orig_send_media_to_user)
    backend = _get_backend_from_main()

    session_dir = get_session_dir_fn()
    add_dirs = []
    if backend in ("codex", "agy", "pig"):
        prefs = load_prefs()
        for d in (prefs.get("add_dirs", []) or [])[:MAX_ADD_DIRS]:
            ok, resolved = validate_add_dir(d)
            if ok:
                add_dirs.append(resolved)

    async def _notify_failure(
        name: str, reason: str, *, queue_on_failure: bool = True
    ) -> None:
        kwargs = {"context_token": context_token, "to_user": from_user}
        if not queue_on_failure:
            kwargs["queue_on_failure"] = False
        await send_to_user(
            client,
            format_artifact_send_failure_notice(_redact_live_key(name), reason),
            **kwargs,
        )

    for idx, (art_name, art_path) in enumerate(artifacts):
        if _live_key_in_path_names(art_name):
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
            if not path_is_under(art_path, session_dir):
                ok_root = False
                for d in add_dirs:
                    if path_is_under(art_path, d):
                        ok_root = True
                        break
                if not ok_root:
                    logger.debug("skip non-allowed artifact: %s", _redact_live_key(art_path))
                    await _notify_failure(art_name, "skipped")
                    continue
            real_path = os.path.realpath(art_path)
            if await asyncio.to_thread(
                is_sensitive_artifact_path, real_path, session_dir
            ):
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
                logger.warning("Artifact not found: %s", _redact_live_key(art_path))
                await _notify_failure(art_name, "not_found")
                continue
            if st.st_nlink > 1:
                logger.warning(
                    "Blocked hardlinked artifact (st_nlink=%d): %s",
                    st.st_nlink, _redact_live_key(real_path),
                )
                await _notify_failure(art_name, "skipped")
                continue
            art_path = real_path
            if _live_key_in_path_names(os.path.basename(art_path)):
                logger.warning(
                    "Blocked artifact with live key in basename: %s",
                    _redact_live_key(art_path),
                )
                await _notify_failure(art_name, "skipped")
                continue
            file_size = st.st_size
            if file_size == 0:
                logger.warning("Artifact is empty (0 bytes), skipping: %s", _redact_live_key(art_path))
                continue
            if file_size > cfg.max_outbound_file_bytes:
                size_mb = file_size / (1024 * 1024)
                logger.info(
                    "Artifact too large (%.1f MB), kept on server: %s",
                    size_mb, _redact_live_key(art_path),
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
                logger.info("Artifact sent: %s -> %s", _redact_live_key(art_name), from_user)
            elif media_result is SendResult.TOKEN_INVALID:
                # send_media_to_user has already queued the file in outbox for
                # delivery on the next inbound token; do NOT append a bogus
                # failure notice behind it.
                logger.info(
                    "Artifact deferred to outbox (context_token invalid): %s -> %s",
                    _redact_live_key(art_name), from_user,
                )
            else:
                logger.warning("Failed to send artifact: %s", _redact_live_key(art_name))
                await _notify_failure(art_name, "send_failed", queue_on_failure=False)
        except Exception as e:
            logger.exception(
                "Error sending artifact %s: %s",
                _redact_live_key(art_name),
                _redact_live_key(str(e)),
            )
            try:
                await _notify_failure(art_name, "error")
            except Exception:
                logger.exception("Failed to notify user about artifact error: %s", _redact_live_key(art_name))
