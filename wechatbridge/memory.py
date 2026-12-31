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
import re
import sys
import threading
import time

from . import memory_embed as embed
from . import memory_recall as recall
from . import memory_store as store
from . import memory_vector as vector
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

# v1.19.0 (oracle O-4): track in-flight background ingest threads so teardown
# never closes httpx clients / SQLite connections under a live embed request.
# ``shutdown_background`` cancels asyncio tasks but CANNOT stop an already
# running asyncio.to_thread, so teardown must join these explicitly.
_ingest_inflight = 0
_ingest_condition = threading.Condition()


def _enter_ingest() -> bool:
    """Register an in-flight ingest so teardown can join it."""
    with _ingest_condition:
        globals()["_ingest_inflight"] += 1
        return True


def _exit_ingest() -> None:
    with _ingest_condition:
        globals()["_ingest_inflight"] -= 1
        _ingest_condition.notify_all()


def wait_for_ingest(timeout_s: float = 5.0) -> bool:
    """Wait until every in-flight ingest thread has left (bounded)."""
    deadline = time.monotonic() + timeout_s
    with _ingest_condition:
        while globals()["_ingest_inflight"] > 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            _ingest_condition.wait(remaining)
    return True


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
    # A prior teardown in this process may have set the vector shutdown flag;
    # re-registering the hooks must reopen vector ingest (reviewer #5).
    vector._shutdown = False
    # v1.19.0: the recall provider gets its own outer timeout. In the default
    # ``none`` configuration the timeout stays 2.0s (never regress the v1.18
    # sqlite busy_timeout window); only vector mode widens the budget (O-6).
    provider = getattr(config, "embed_provider", "none")
    if provider == "none":
        timeout_s = 2.0
    else:
        timeout_s = max(2.0, float(getattr(config, "recall_timeout_s", 3.0)) + 0.5)
    register_context_provider(_PROVIDER, timeout_s=timeout_s)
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
        # v1.19.0 (oracle O-3): signal the shutdown flag FIRST so no new
        # background embed I/O starts, then stop + JOIN every reindex worker
        # BEFORE closing any connection or client. If a thread is still in
        # flight we leave the connection to the OS at process exit rather than
        # close it under a live cursor (WAL corruption / httpx RuntimeError).
        vector._shutdown = True
        # Stop the reindex jobs AND wait for in-flight ingest threads with a
        # shared 5.0s ceiling; close only when BOTH have fully drained.
        reindex_stopped = vector.stop_all_reindex_jobs(timeout=5.0)
        ingest_stopped = wait_for_ingest(timeout_s=5.0)
        if reindex_stopped and ingest_stopped:
            embed.close_http_clients()
            recall.invalidate_vector_state()
            vector.invalidate_cache()
            store.close_all_memory_connections()
        else:
            logger.warning("memory teardown: vector work still active; deferred close")
        _hooks_registered = False
        logger.info("persistent memory disabled")


# ---------------------------------------------------------------------------
# Input normalisation / redaction
# ---------------------------------------------------------------------------
_RECALL_HEADER_MARKER = "[可能相关的历史 · 自动召回 · 仅供参考，可能已过时]"
_RECALL_ITEM_LINE_RE = re.compile(r"^\d+\.\s+\d{4}-\d{2}-\d{2}（")


def _strip_recall_header(text: str) -> str:
    """Strip a leading auto-recall block prepended by prompting.py, preserving user text after it."""
    if not text:
        return ""
    stripped = text.lstrip()
    if not stripped.startswith(_RECALL_HEADER_MARKER):
        return text.strip()
    parts = stripped.split("\n\n")
    if len(parts) < 2:
        return ""
    idx = 1
    while idx < len(parts) and _RECALL_ITEM_LINE_RE.match(parts[idx].lstrip()):
        idx += 1
    return "\n\n".join(parts[idx:]).strip()


def _normalize_user_text(rec: TurnRecord, session_dir: str = "") -> str:
    if rec.pre_assembly_user_text:
        text = rec.pre_assembly_user_text.strip()
    else:
        raw = rec.user_text or rec.raw_user_text or ""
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
    if getattr(rec, "cancelled", False):
        # Cancelled mid-flight (/stop, relogin drain): the reply was
        # interrupted and must never enter persistent memory.
        return
    if rec.consumed_pending_confirm:
        # The reply that just approved/executed a pending confirm must never
        # be ingested into the just-cleared store.
        return
    from .tavern_rp import is_rp_mode_active
    if rec.rp_turn or is_rp_mode_active():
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
    artifacts = json.dumps(
        [
            security.redact_sensitive_text(str(a), session_dir)
            for a in (getattr(res, "artifacts", []) or [])
        ],
        ensure_ascii=False,
    )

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


def _vector_stopped() -> bool:
    """True during process teardown; checked before any background embed I/O."""
    return bool(getattr(vector, "_shutdown", False))


def _ingest_turn_vectors_sync(
    conn, base: str, turn_id: int, user_text: str, reply_text: str,
    media_items: tuple, sha_by_ord: dict, now: float,
) -> int:
    """Compute + persist text/image vectors for one ingested turn.

    Runs INSIDE the same background worker as the text/media insert, but in a
    fully isolated try/except: any failure only logs WARNING and leaves the
    already-committed text/media rows intact (the row stays eligible for a
    later ``/memory reindex``). Returns the number of vectors written.
    """
    if _vector_stopped() or getattr(config, "embed_provider", "none") == "none":
        return 0
    # NOTE: image-only filtering happens on the archived-media lookup below
    # (``AND kind = 'image'``); ordinary files still archive + turn_media as
    # usual and are simply never sent to embed_image (reviewer #2).
    embedder = embed.get_embedder()
    model, dim = embedder.model_id, embedder.dim
    if not model or dim <= 0:
        return 0
    # Daily-cap guard: skip vector work (no partial spend) when exhausted.
    try:
        if not embed.can_spend_tokens(conn):
            return 0
    except Exception as e:
        logger.warning("vector ingest budget check failed: %s", type(e).__name__)
        return 0
    written = 0
    # Turn text vector: user question + reply keypoints, byte-capped.
    text = f"{user_text}\n{reply_text}".encode("utf-8")[:8192].decode("utf-8", errors="ignore")
    try:
        vec = (embedder.embed_text([text]) or [None])[0]
        blob = embed.pack_f32(vec, dim) if vec else None
        if blob is not None:
            oid = str(int(turn_id))
            conn.execute(
                "INSERT OR REPLACE INTO embeddings"
                "(owner_type,owner_id,model,dim,vec,created) VALUES(?,?,?,?,?,?)",
                ("turn", oid, model, int(dim), blob, now),
            )
            vector.upsert_embedding(
                (os.path.abspath(os.path.join(base, "memory.db")), "turn", model, int(dim)),
                oid, vec,
            )
            written += 1
    except Exception as e:
        logger.warning("turn vector ingest failed: %s", type(e).__name__)
    # New image vectors: only for image-capable embedders and non-sensitive
    # archived paths.
    if embedder.supports_image and sha_by_ord:
        media_root = os.path.join(base, "media")
        for sha in sha_by_ord.values():
            if _vector_stopped():
                break
            try:
                row = conn.execute(
                    "SELECT rel_path, mime FROM media "
                    "WHERE sha256 = ? AND kind = 'image'", (sha,)
                ).fetchone()
                if not row or not row[0]:
                    continue
                path = os.path.join(media_root, row[0])
                if security.is_sensitive_artifact_path(path, ""):
                    continue
                vec = embedder.embed_image(path, row[1] or "")
                blob = embed.pack_f32(vec, dim) if vec else None
                if blob is not None:
                    conn.execute(
                        "INSERT OR REPLACE INTO embeddings"
                        "(owner_type,owner_id,model,dim,vec,created) VALUES(?,?,?,?,?,?)",
                        ("media", sha, model, int(dim), blob, now),
                    )
                    vector.upsert_embedding(
                        (os.path.abspath(os.path.join(base, "memory.db")), "media", model, int(dim)),
                        sha, vec,
                    )
                    written += 1
            except Exception as e:
                logger.warning("media vector ingest failed: %s", type(e).__name__)
    return written


def _ingest_turn_sync(p: dict) -> None:
    """Run in a worker thread: write the turn + media to SQLite."""
    started = time.monotonic()
    now = float(p.get("ts") or _now())
    count_media = 0
    _enter_ingest()
    try:
        base = store.ensure_memory_dirs(p["instance"])
        db_path = os.path.join(base, "memory.db")
        store.init_db(db_path)
        conn = store.get_connection(db_path)
        session_dir = p.get("session_dir", "")
        dedup = p["dedup_key"]

        # Fast-path idempotency check before doing disk archiving / Pillow dhash.
        if dedup:
            exist = conn.execute(
                "SELECT id, reply_text FROM turns WHERE dedup_key = ?", (dedup,)
            ).fetchone()
            if exist and not (not (exist[1] or "").strip() and (p["reply_text"] or "").strip()):
                return  # idempotent: already ingested

        # Step 1 (outside SQLite write transaction): archive files & compute dhash
        # so the write lock is never held across filesystem I/O or Pillow work.
        media_root = os.path.join(base, "media")
        prepared_media: list[tuple[str, str, str, int, str, str, str, str]] = []
        for item in p["media"]:
            if getattr(item, "kind", "") in ("voice", "video"):
                # voice is transcript-only, already in user_text; video stays
                # under session videos/ TTL — never archive the whole file
                # (would double 100 MiB on disk and bypass the videos TTL).
                continue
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
            prepared_media.append((
                sha, getattr(item, "kind", ""), getattr(item, "mime", ""),
                size, rel, getattr(item, "original_name", ""), dhash, fp,
            ))

        # Step 2: ONE atomic BEGIN IMMEDIATE transaction for epoch + turns +
        # media + turn_media so concurrent _cleanup_orphan_media can never see
        # an unlinked media row or cascade-delete a live turn_media link.
        sha_by_ord: dict = {}
        dedup_filled_id: int | None = None
        turn_id = None
        conn.execute("BEGIN IMMEDIATE")
        try:
            target_epoch = store.current_epoch(conn)
            if target_epoch > store.get_epoch(conn):
                conn.execute(
                    "INSERT OR REPLACE INTO meta(k, v) VALUES ('epoch', ?)",
                    (str(target_epoch),),
                )
            if dedup:
                exist = conn.execute(
                    "SELECT id, reply_text FROM turns WHERE dedup_key = ?", (dedup,)
                ).fetchone()
                if exist:
                    if not (exist[1] or "").strip() and (p["reply_text"] or "").strip():
                        conn.execute(
                            "UPDATE turns SET ts = ?, epoch = ?, backend = ?, model = ?, "
                            "status = ?, continued = ?, send_ok = ?, reply_text = ?, "
                            "artifacts_json = ? WHERE id = ?",
                            (now, target_epoch, p["backend"], p["model"], p["status"],
                             1 if p["continued"] else 0,
                             None if p["send_ok"] is None else (1 if p["send_ok"] else 0),
                             p["reply_text"], p["artifacts"], exist[0]),
                        )
                        dedup_filled_id = exist[0]
                        turn_id = exist[0]
                    else:
                        conn.execute("ROLLBACK")
                        return  # idempotent: already ingested
            if turn_id is None:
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

            for sha, kind, mime, size, rel, orig_name, dhash, _fp in prepared_media:
                # Refresh last_used (LRU, not FIFO), restore a non-empty rel_path
                # after a prior eviction, and correct size (oracle/reviewer media).
                conn.execute(
                    "INSERT INTO media(sha256, kind, mime, size, rel_path, "
                    "original_name, dhash, first_seen, last_used) VALUES(?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(sha256) DO UPDATE SET "
                    "last_used=excluded.last_used, rel_path=excluded.rel_path, "
                    "size=excluded.size",
                    (sha, kind, mime, size, rel, orig_name, dhash, now, now),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO turn_media(turn_id, sha256, ord) VALUES(?,?,?)",
                    (turn_id, sha, count_media),
                )
                sha_by_ord[count_media] = sha
                count_media += 1
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

        if dedup_filled_id is not None:
            logger.info("memory_dedup_filled turn_id=%d", dedup_filled_id)

        # If a previously-orphaned file with the same sha256 was unlinked on
        # disk by a concurrent orphan cleanup right before COMMIT, restore the
        # disk copy now that our turn_media link is committed.
        for sha, _kind, _mime, _size, rel, _orig, _dhash, fp in prepared_media:
            dst = os.path.join(media_root, rel)
            if not os.path.isfile(dst) and fp and os.path.isfile(fp):
                store.archive_media(fp, media_root, sha)

        store.evict_media_lru(media_root, conn)
        # v1.19.0: vector enrichment is a SEPARATE isolated step AFTER all
        # text/media rows are safely in SQLite. It never blocks or discards
        # the committed turn; failures leave the row for /memory reindex.
        vector_count = 0
        try:
            vector_count = _ingest_turn_vectors_sync(
                conn, base, turn_id, p["user_text"], p["reply_text"],
                tuple(p["media"]), sha_by_ord, now,
            )
        except Exception as e:
            logger.warning("vector ingest isolated failure: %s", type(e).__name__)
        logger.info(
            "memory_ingest turn_id=%d epoch=%d media=%d vectors=%d elapsed_ms=%.1f",
            turn_id, target_epoch, count_media, vector_count,
            (time.monotonic() - started) * 1000,
        )
    except Exception:
        logger.warning("memory ingest failed (isolated): %s", type(sys.exc_info()[1]).__name__)
    finally:
        _exit_ingest()


# ---------------------------------------------------------------------------
# Business handlers for /recall and /memory (wired by Commit 3)
# ---------------------------------------------------------------------------
def _cleanup_orphan_media(conn) -> None:
    """Atomically remove unreferenced media rows in a transaction, then unlink disk files."""
    base = ""
    try:
        for row in conn.execute("PRAGMA database_list").fetchall():
            if row[1] == "main" and row[2]:
                base = os.path.dirname(os.path.abspath(row[2]))
                break
    except Exception:
        pass
    if not base:
        base = store.memory_dir()

    deleted_rels: list[str] = []
    conn.execute("BEGIN IMMEDIATE")
    try:
        orphans = conn.execute(
            "SELECT m.sha256, m.rel_path FROM media m WHERE NOT EXISTS "
            "(SELECT 1 FROM turn_media tm WHERE tm.sha256 = m.sha256)"
        ).fetchall()
        for sha, rel in orphans:
            cur = conn.execute(
                "DELETE FROM media WHERE sha256 = ? AND NOT EXISTS "
                "(SELECT 1 FROM turn_media tm WHERE tm.sha256 = media.sha256)",
                (sha,),
            )
            if cur.rowcount > 0:
                # v1.19.0: drop the orphan's media vectors in the same transaction.
                conn.execute(
                    "DELETE FROM embeddings WHERE owner_type = 'media' AND owner_id = ?",
                    (sha,),
                )
                if rel:
                    deleted_rels.append(rel)
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise

    media_root = os.path.join(base, "media")
    for rel in deleted_rels:
        try:
            os.unlink(os.path.join(media_root, rel))
        except OSError:
            pass


def _vector_status(conn=None) -> dict:
    """Vector model / dimension / index coverage / reindex / daily usage."""
    provider = getattr(config, "embed_provider", "none")
    model = ""
    dim = 0
    if provider != "none":
        try:
            e = embed.get_embedder()
            model, dim = e.model_id, e.dim
        except Exception:
            pass
    indexed_turns = 0
    indexed_media = 0
    if conn is not None and model and dim > 0:
        try:
            indexed_turns = int(conn.execute(
                "SELECT COUNT(*) FROM embeddings WHERE owner_type='turn' AND model=? AND dim=?",
                (model, int(dim)),
            ).fetchone()[0])
            indexed_media = int(conn.execute(
                "SELECT COUNT(*) FROM embeddings WHERE owner_type='media' AND model=? AND dim=?",
                (model, int(dim)),
            ).fetchone()[0])
        except Exception:
            pass
    ri = vector.get_reindex_status()
    try:
        budget = embed.get_daily_token_stats(conn=conn) if conn is not None else embed.get_daily_token_stats()
    except Exception:
        budget = {"day": "", "used": 0, "limit": int(getattr(config, "embed_daily_token_limit", 500000) or 0)}
    return {
        "embed_provider": provider,
        "embed_model": model,
        "embed_dim": int(dim),
        "rerank_enabled": bool(getattr(config, "recall_rerank_enabled", False)),
        "indexed_turns": indexed_turns,
        "indexed_media": indexed_media,
        "reindex_running": bool(ri.get("running")),
        "reindex_processed": int(ri.get("processed", 0)),
        "reindex_total": int(ri.get("total", 0)),
        "reindex_stopped": bool(ri.get("stopped")),
        "tokens_day": budget.get("day", ""),
        "tokens_used": int(budget.get("used", 0)),
        "tokens_limit": int(budget.get("limit", 0)),
    }


def memory_reindex(stop: bool = False) -> dict:
    """Start / stop / report a background reindex job (slash-command seam).

    ``stop=True`` signals the active job; otherwise a new job is started unless
    one is already running. Always returns a status dict (no user content).
    """
    if stop:
        vector.stop_reindex()
        return vector.get_reindex_status()
    started = vector.start_reindex(rate_limit_s=0.05)
    status = vector.get_reindex_status()
    status.update(started)
    return status


def run_reindex_sync() -> dict:
    """Run a synchronous reindex to completion (deployment backfill seam)."""
    return vector.run_reindex_sync()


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
            **_vector_status(),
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
        **_vector_status(conn),
    }


def set_recall_enabled(enabled: bool) -> None:
    # Write path: the db must exist before setting a meta key.
    store.ensure_memory_dirs()
    store.init_db()
    store.set_meta("recall_enabled", "on" if enabled else "off")


def memory_stats() -> dict:
    if not store.db_exists():
        return {"turns": 0, "media": 0, "media_bytes": 0, "epoch": 1,
                "db_bytes": 0, "recall_enabled": "on", **_vector_status()}
    conn = store.get_connection()
    stats = store.get_stats(conn)
    dbp = store.db_path_for_instance()
    stats["db_bytes"] = os.path.getsize(dbp) if os.path.isfile(dbp) else 0
    stats["recall_enabled"] = str(store.get_meta("recall_enabled", "on", conn))
    stats.update(_vector_status(conn))
    return stats


def memory_forget(keyword: str = "", turn_id: int | None = None) -> int:
    if not store.db_exists():
        return 0
    conn = store.get_connection()
    if turn_id is not None:
        deleted = store.forget_turns([turn_id], conn)
        _cleanup_orphan_media(conn)  # shared with keyword mode
        recall.invalidate_vector_state()  # drop recall provider's stale matrix
        vector.invalidate_cache(store.db_path_for_instance())  # + any other cache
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
    recall.invalidate_vector_state()  # drop recall provider's stale matrix
    vector.invalidate_cache(store.db_path_for_instance())  # + any other cache
    return deleted


def memory_wipe() -> None:
    """Clear all memory rows and media files; epoch stays monotonic (S5)."""
    if not store.db_exists():
        return
    store.wipe_memory()
    recall.invalidate_vector_state()  # drop recall provider's stale matrix
    vector.invalidate_cache(store.db_path_for_instance())  # + any other cache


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
