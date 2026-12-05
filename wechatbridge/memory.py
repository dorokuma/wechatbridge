"""L4 persistent-memory lifecycle + async post-run ingest (v1.18.0).

* ``setup_memory`` / ``teardown_memory`` are gated by ``config.memory_enabled``.
  When OFF: zero provider/hook registration, no ``memory/`` directory created.
* The synchronous post-run hook only filters/snapshots; all SQLite/media work
  happens in ``asyncio.to_thread`` via ``postrun.submit_background``. A full
  background queue only logs a WARNING — it never blocks the message path.
* INFO logs contain ONLY counters (turn id, epoch, media count, bytes, elapsed).
  Never user text, keywords or file names.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import sys
import time

from . import memory_recall as recall
from . import memory_store as store
from . import security
from .config import config
from .media import MediaItem
from .postrun import TurnRecord, register_post_run_hook, clear_post_run_hooks, submit_background
from .prompting import clear_context_providers, register_context_provider
from .result import RunStatus
from .workspace import get_session_dir

logger = logging.getLogger("wechatbridge.memory")

_hooks_registered = False
_PROVIDER = recall.memory_context_provider


def _now() -> float:
    """Injectable wall clock for ingest timestamp snapshots (test seam)."""
    return time.time()


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------
def setup_memory() -> None:
    """Register provider + hook (only when memory is enabled).

    Runs inside ``asyncio.to_thread`` (see ``main._setup_memory``), so seeding
    the in-memory epoch floor from an EXISTING db here is legal. Never creates
    an empty db/directory:
    cold start stays zero-footprint until the first real ingest.
    """
    global _hooks_registered
    if not getattr(config, "memory_enabled", False):
        return
    if _hooks_registered:
        return
    if store.db_exists():
        store.seed_epoch_floor()
    register_context_provider(_PROVIDER)
    register_post_run_hook(_post_run_hook)
    _hooks_registered = True
    logger.info("persistent memory enabled")


def teardown_memory() -> None:
    """Unregister provider + hook and close this process's db connections."""
    global _hooks_registered
    if not _hooks_registered:
        return
    try:
        clear_context_providers()
    finally:
        clear_post_run_hooks()
        store.close_all_memory_connections()
        _hooks_registered = False
        logger.info("persistent memory disabled")


# ---------------------------------------------------------------------------
# Input normalisation / redaction
# ---------------------------------------------------------------------------
def _strip_recall_header(text: str) -> str:
    if not text:
        return ""
    marker = "[可能相关的历史 · 自动召回 · 仅供参考，可能已过时]"
    if marker in text:
        text = text.split(marker, 1)[0]
    return text.strip()


def _normalize_user_text(rec: TurnRecord, session_dir: str = "") -> str:
    raw = rec.pre_assembly_user_text or rec.user_text or rec.raw_user_text or ""
    text = _strip_recall_header(raw)
    # Synthetic scaffolding: normalise to stable markers (never store the
    # generic "please describe this image" prompt as a user question).
    if text in ("请描述这张图片的内容", "请描述图片", "请分析这个文件", "请分析文件"):
        text = "[图片]" if "图片" in text else "[文件]"
    text = security.redact_sensitive_text(text, session_dir=session_dir)
    cap = int(getattr(config, "memory_reply_max_bytes", 16384))
    encoded = text.encode("utf-8")
    if len(encoded) > cap:
        text = encoded[:cap].decode("utf-8", errors="ignore")
    return text


def _normalize_reply(rec: TurnRecord, session_dir: str = "") -> str:
    res = rec.run_result
    if res is None or getattr(res, "is_empty", False):
        return ""
    status = getattr(res, "status", None)
    ok = (status == RunStatus.OK) if status is not None else bool(getattr(res, "ok", False))
    if not ok:
        return ""
    reply = getattr(res, "text", "") or ""
    reply = security.redact_sensitive_text(reply, session_dir=session_dir)
    cap = int(getattr(config, "memory_reply_max_bytes", 16384))
    encoded = reply.encode("utf-8")
    if len(encoded) > cap:
        reply = encoded[:cap].decode("utf-8", errors="ignore")
    return reply


def _canonical_dedup_key(rec: TurnRecord, user_text: str) -> str | None:
    ids = sorted({s for s in rec.source_msg_ids if s})
    if not ids:
        return None
    payload = "|".join(ids)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Synchronous post-run hook (lightweight: filter + snapshot + enqueue)
# ---------------------------------------------------------------------------
def _post_run_hook(rec: TurnRecord) -> None:
    if not getattr(config, "memory_enabled", False):
        return
    if rec.consumed_pending_confirm:
        # The reply that just approved/executed a pending confirm must never
        # be ingested into the just-cleared store.
        return
    # v1.18.0: the ONLY source of truth for an epoch boundary is the success
    # card gate in slash_meta (`rec.epoch_boundary`). No raw-text fallback —
    # a 🔴/🟡 error card must never advance the epoch (oracle O2).
    boundary = bool(rec.epoch_boundary)
    if boundary:
        # Pure in-memory, monotonic advance -> the very next message is already
        # in a new epoch even if the async db write is late or dropped. Run in
        # a worker thread via submit_background (never open SQLite here).
        target = store.bump_epoch_floor()
        submit_background(lambda t=target: asyncio.to_thread(_persist_epoch_floor, t))
        return  # control commands NEVER enter the turns table

    if rec.is_control_cmd:
        return

    session_dir = get_session_dir()
    user_text = _normalize_user_text(rec, session_dir)
    media = tuple(rec.media_items or ())
    if not user_text and not media:
        return

    reply_text = _normalize_reply(rec, session_dir)
    instance = getattr(config, "instance", "default")
    dedup_key = _canonical_dedup_key(rec, user_text)
    backend = rec.backend or ""
    res = rec.run_result
    model = getattr(res, "model", "") or ""
    status = getattr(res, "status", None)
    status_s = getattr(status, "value", str(status)) if status is not None else ""
    continued = bool(getattr(res, "continued", False))
    send_ok = rec.send_ok
    artifacts = json.dumps(getattr(res, "artifacts", []) or [], ensure_ascii=False)

    payload = {
        "epoch": None, "ts": _now(), "user_text": user_text,
        "reply_text": reply_text, "media": media, "instance": instance,
        "dedup_key": dedup_key, "backend": backend, "model": model,
        "status": status_s, "continued": continued, "send_ok": send_ok,
        "artifacts": artifacts, "session_dir": session_dir,
    }
    try:
        submit_background(lambda p=payload: asyncio.to_thread(_ingest_turn_sync, p))
    except Exception:
        logger.warning("memory ingest submit failed (isolated)")


def _persist_epoch_floor(target: int) -> None:
    """Worker thread: persist the monotone epoch floor from a /new|/clear.

    Uses ``max(db_epoch, target)`` so a delayed/reordered job can never roll a
    persisted epoch backwards (oracle M2). Does NOT create an empty db when
    none exists yet (cold start).
    """
    try:
        if not store.db_exists():
            return
        base = store.ensure_memory_dirs()
        db_path = os.path.join(base, "memory.db")
        store.init_db(db_path)
        conn = store.get_connection(db_path)
        current = store.get_epoch(conn)
        if target > current:
            store.set_meta("epoch", str(target), conn)
        logger.info("memory epoch persisted=%d", max(current, target))
    except Exception:
        logger.warning("epoch persist failed (isolated): %s", type(sys.exc_info()[1]).__name__)


def _ingest_turn_sync(p: dict) -> None:
    """Run in a worker thread: write the turn + media to SQLite."""
    started = time.monotonic()
    now = float(p.get("ts") or _now())
    count_media = 0
    try:
        base = store.ensure_memory_dirs(p["instance"])
        db_path = os.path.join(base, "memory.db")
        store.init_db(db_path)
        conn = store.get_connection(db_path)
        target_epoch = store.current_epoch(conn)
        # Bind every write (including the epoch floor) to this payload's db
        # path, so a cold-start /new followed by a turn persists its epoch
        # and the value survives a restart without rolling back.
        if target_epoch > store.get_epoch(conn):
            store.set_meta("epoch", str(target_epoch), conn)
        session_dir = p.get("session_dir", "")

        dedup = p["dedup_key"]
        if dedup:
            exist = conn.execute("SELECT id FROM turns WHERE dedup_key = ?", (dedup,)).fetchone()
            if exist:
                return  # idempotent: already ingested
        cur = conn.execute(
            "INSERT INTO turns(ts, epoch, backend, model, status, continued, send_ok, "
            "dedup_key, user_text, reply_text, artifacts_json) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (now, target_epoch, p["backend"], p["model"], p["status"],
             1 if p["continued"] else 0,
             None if p["send_ok"] is None else (1 if p["send_ok"] else 0),
             dedup, p["user_text"], p["reply_text"], p["artifacts"]),
        )
        turn_id = cur.lastrowid
        media_root = os.path.join(base, "media")
        for item in p["media"]:
            if getattr(item, "kind", "") == "voice":
                continue  # voice is transcript-only, already in user_text
            fp = getattr(item, "local_path", "")
            if not fp or not os.path.isfile(fp):
                continue
            # Never archive a credential / internal-state artifact into memory.
            if security.is_sensitive_artifact_path(fp, session_dir):
                continue
            sha = getattr(item, "sha256", "") or store.sha256_file(fp)
            rel = store.archive_media(fp, media_root, sha)
            if not rel:
                continue
            dhash = store.compute_image_dhash(fp) if getattr(item, "kind", "") == "image" else ""
            size = getattr(item, "size", 0) or 0
            if size <= 0:
                try:
                    size = os.path.getsize(fp)
                except OSError:
                    size = 0
            # Refresh last_used (LRU, not FIFO), restore a non-empty rel_path
            # after a prior eviction, and correct size (oracle/reviewer media).
            conn.execute(
                "INSERT INTO media(sha256, kind, mime, size, rel_path, "
                "original_name, dhash, first_seen, last_used) VALUES(?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(sha256) DO UPDATE SET "
                "last_used=excluded.last_used, rel_path=excluded.rel_path, "
                "size=excluded.size",
                (sha, getattr(item, "kind", ""), getattr(item, "mime", ""),
                 size, rel, getattr(item, "original_name", ""),
                 dhash, now, now),
            )
            conn.execute(
                "INSERT OR IGNORE INTO turn_media(turn_id, sha256, ord) VALUES(?,?,?)",
                (turn_id, sha, count_media),
            )
            count_media += 1
        store.evict_media_lru(media_root, conn)
        logger.info(
            "memory_ingest turn_id=%d epoch=%d media=%d elapsed_ms=%.1f",
            turn_id, target_epoch, count_media, (time.monotonic() - started) * 1000,
        )
    except Exception:
        logger.warning("memory ingest failed (isolated): %s", type(sys.exc_info()[1]).__name__)


# ---------------------------------------------------------------------------
# Business handlers for /recall and /memory (wired by Commit 3)
# ---------------------------------------------------------------------------
def _cleanup_orphan_media(conn) -> None:
    """Remove media rows (and disk files) with no remaining turn_media link."""
    orphans = conn.execute(
        "SELECT m.sha256, m.rel_path FROM media m WHERE NOT EXISTS "
        "(SELECT 1 FROM turn_media tm WHERE tm.sha256 = m.sha256)"
    ).fetchall()
    base = store.memory_dir()
    for sha, rel in orphans:
        if rel:
            try:
                os.unlink(os.path.join(base, "media", rel))
            except OSError:
                pass
        conn.execute("DELETE FROM media WHERE sha256 = ?", (sha,))


def recall_status() -> dict:
    # Cold start: never create an empty db just to answer a status query.
    if not store.db_exists():
        return {
            "enabled": "on", "epoch": 1, "fts_mode": "like",
            "max_items": int(getattr(config, "recall_max_items", 3)),
            "budget_bytes": int(getattr(config, "recall_budget_bytes", 2400)),
            "half_life_days": float(getattr(config, "recall_half_life_days", 90.0)),
            "image_hamming": int(getattr(config, "recall_image_hamming", 6)),
            "exclude_recent_turns": int(getattr(config, "recall_exclude_recent_turns", 10)),
            "exclude_recent_minutes": int(getattr(config, "recall_exclude_recent_minutes", 30)),
        }
    conn = store.get_connection()
    return {
        "enabled": str(store.get_meta("recall_enabled", "on", conn)),
        "epoch": store.current_epoch(conn),
        "fts_mode": "fts5+trigram" if store.fts_trigram_available() else "like",
        "max_items": int(getattr(config, "recall_max_items", 3)),
        "budget_bytes": int(getattr(config, "recall_budget_bytes", 2400)),
        "half_life_days": float(getattr(config, "recall_half_life_days", 90.0)),
        "image_hamming": int(getattr(config, "recall_image_hamming", 6)),
        "exclude_recent_turns": int(getattr(config, "recall_exclude_recent_turns", 10)),
        "exclude_recent_minutes": int(getattr(config, "recall_exclude_recent_minutes", 30)),
    }


def set_recall_enabled(enabled: bool) -> None:
    # Write path: the db must exist before setting a meta key.
    store.ensure_memory_dirs()
    store.init_db()
    store.set_meta("recall_enabled", "on" if enabled else "off")


def memory_stats() -> dict:
    if not store.db_exists():
        return {"turns": 0, "media": 0, "media_bytes": 0, "epoch": 1,
                "db_bytes": 0, "recall_enabled": "on"}
    conn = store.get_connection()
    stats = store.get_stats(conn)
    dbp = store.db_path_for_instance()
    stats["db_bytes"] = os.path.getsize(dbp) if os.path.isfile(dbp) else 0
    stats["recall_enabled"] = str(store.get_meta("recall_enabled", "on", conn))
    return stats


def memory_forget(keyword: str = "", turn_id: int | None = None) -> int:
    if not store.db_exists():
        return 0
    conn = store.get_connection()
    if turn_id is not None:
        deleted = store.forget_turns([turn_id], conn)
        _cleanup_orphan_media(conn)  # shared with keyword mode
        return deleted
    if not keyword:
        return 0
    rows = conn.execute(
        "SELECT id FROM turns WHERE INSTR(LOWER(user_text), LOWER(?)) > 0 "
        "OR INSTR(LOWER(reply_text), LOWER(?)) > 0",
        (keyword, keyword),
    ).fetchall()
    ids = [r[0] for r in rows]
    deleted = store.forget_turns(ids, conn)
    _cleanup_orphan_media(conn)
    return deleted


def memory_wipe() -> None:
    """Clear all memory rows and media files; epoch stays monotonic (S5)."""
    if not store.db_exists():
        return
    store.wipe_memory()


def last_recall() -> dict:
    return recall.get_last_recall()


def execute_memory_wipe() -> str:
    """Confirm-time local wipe: no LLM, no user content in logs.

    Runs in a worker thread (caller uses ``asyncio.to_thread``). Returns a
    bridge-formatted card safe to send straight to the user.
    """
    from .formatting import format_error, format_ok

    try:
        memory_wipe()
        logger.info("[AUDIT] memory wipe executed")
        return format_ok("持久记忆已清空", "本实例的全部历史记忆已删除；会话纪元保持不变。")
    except Exception:
        logger.warning("memory wipe failed (isolated): %s", type(sys.exc_info()[1]).__name__)
        return format_error("记忆操作失败", "清空持久记忆时出错，请稍后重试。")
