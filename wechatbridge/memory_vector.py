"""L2.7 vector matrix cache, pure-Python cosine fallback and reindex engine (v1.19.0).

Depends on ``config`` / ``memory_embed`` / ``memory_store``; ``numpy`` is loaded
lazily only when embedding is enabled, so the default install pays zero import
and memory cost.  All writes to a cache row happen under a per-cache lock;
``search_top_k`` takes a zero-copy reference snapshot under ``active_readers``
gating OUTSIDE the lock, writers append strictly beyond ``mat[:size]`` and only
COW-copy on overwrite or eviction when ``active_readers > 0``, so resizing or
updating the shared ndarray can never race a concurrent search.

All embedding vectors are L2-normalised at write time, so cosine similarity is
a plain dot product clamped to [-1, 1].
"""

from __future__ import annotations

import logging
import math
import operator
import os
import sqlite3
import threading
import time
import weakref

from . import memory_embed as embed
from . import memory_store as store
from .config import config

logger = logging.getLogger("wechatbridge.memory.vector")

_np = None
_np_lock = threading.Lock()


def _get_np():
    """Lazily import numpy (None when unavailable or disabled)."""
    global _np
    if _np is None:
        with _np_lock:
            if _np is None:
                try:
                    import numpy as _numpy
                    _np = _numpy
                except ImportError:
                    _np = False  # sentinel: tried and unavailable
    return _np if _np is not False else None


class VectorIndexCache:
    """Thread-safe per-(db, owner_type, model, dim) float32 matrix cache."""

    def __init__(self, max_rows: int | None = None):
        self.max_rows = int(max_rows or getattr(config, "embed_cache_max_rows", 20000) or 20000)
        # Each cache entry is guarded by its OWN lock. The lock covers resize,
        # alive_mask, invalidate and the snapshot copy; matmul runs outside.
        self._entries: dict[tuple, dict] = {}
        self._guard = threading.Lock()
        # Register for process-wide invalidation / incremental upsert so the
        # async ingest path can reach a cache created by the recall provider.
        with _all_caches_lock:
            _all_caches.add(self)

    def _entry(self, key: tuple, create: bool = True) -> dict | None:
        with self._guard:
            entry = self._entries.get(key)
            if entry is None and create:
                entry = {
                    "lock": threading.Lock(), "matrix": None, "size": 0,
                    "ids": [], "id_to_idx": {}, "alive": [],
                    "active_readers": 0,
                    # ``_loaded`` is False until _load_from_db has read the FULL
                    # row set. An entry created by an incremental upsert is only
                    # a partial view (oracle O-2 / reviewer #2). ``_pyvecs`` is
                    # the numpy-free unit-vector snapshot, index-aligned to ids
                    # (kept empty when numpy is active to avoid boxed float RSS).
                    "_loaded": False, "_pyvecs": [],
                }
                self._entries[key] = entry
            return entry

    def invalidate_cache(self, key: tuple | None = None, db_path: str | None = None) -> None:
        """Drop one key or (when key is None) every entry for a db."""
        if key is not None:
            with self._guard:
                self._entries.pop(key, None)
            return
        if db_path is None:
            with self._guard:
                self._entries.clear()
            return
        abs_path = os.path.abspath(db_path)
        with self._guard:
            stale = [k for k in self._entries if k[0] == abs_path]
            for k in stale:
                self._entries.pop(k, None)

    def _load_from_db(self, key: tuple, conn=None) -> None:
        db_path, owner_type, model, dim = key
        conn = conn or store.get_connection(db_path)
        # Keep the NEWEST `max_rows` rows (bounded load must not keep the
        # oldest prefix: that makes recently-written vectors permanently
        # unreachable for the life of the process). The extra fetch slack lets
        # us drop rows displaced by pre-load upserts without cutting off a
        # just-upserted id (oracle finding 2).
        fetch_limit = max(self.max_rows * 2, self.max_rows + 64)
        rows = conn.execute(
            "SELECT owner_id, vec FROM embeddings "
            "WHERE owner_type = ? AND model = ? AND dim = ? ORDER BY created DESC LIMIT ?",
            (owner_type, model, int(dim), int(fetch_limit)),
        ).fetchall()
        np = _get_np()
        d = int(dim)
        if np is not None:
            expected_bytes = d * 4
            db_ids: list[str] = []
            n = 0
            db_mat = np.empty((len(rows), d), dtype=np.float32) if rows and d > 0 else None
            if db_mat is not None:
                for owner_id, blob in rows:
                    if blob is None or len(blob) != expected_bytes:
                        continue
                    db_mat[n] = np.frombuffer(blob, dtype="<f4")
                    db_ids.append(str(owner_id))
                    n += 1
            if n == 0 or db_mat is None:
                db_mat = np.zeros((0, d), dtype=np.float32)
            else:
                db_mat = db_mat[:n]
                finite_mask = np.isfinite(db_mat).all(axis=1)
                norms = np.linalg.norm(db_mat, axis=1)
                valid_mask = finite_mask & np.isfinite(norms) & (norms >= 1e-12)
                need_norm = valid_mask & (np.abs(norms - 1.0) > 1e-3)
                if np.any(need_norm):
                    db_mat[need_norm] /= norms[need_norm, None]
                if not np.all(valid_mask):
                    db_mat = db_mat[valid_mask]
                    db_ids = [oid for oid, ok in zip(db_ids, valid_mask) if ok]

            entry = self._entry(key)
            with entry["lock"]:
                # Pre-load upserts are authoritative: keep their newer vectors
                # so stale DB BLOBs never win (oracle #2/#3), and store rows in
                # oldest->newest order (DB rows reversed oldest->newest first,
                # pre-load upserts in write order after) so index 0 is always
                # oldest and matches upsert_embedding's eviction (oracle #1).
                pre_size = entry["size"]
                pre_ids = list(entry.get("ids", [])[:pre_size])
                pre_mat = entry.get("matrix")
                pre_pyvecs = list(entry.get("_pyvecs", [])[:pre_size])
                pre_keep_ids: list[str] = []
                pre_keep_rows: list = []
                seen: set[str] = set()
                for idx_pre, oid in enumerate(pre_ids):
                    if oid in seen:
                        continue
                    if pre_mat is not None and idx_pre < pre_mat.shape[0]:
                        vec_row = pre_mat[idx_pre]
                    elif idx_pre < len(pre_pyvecs):
                        vec_row = np.asarray(pre_pyvecs[idx_pre], dtype=np.float32)
                    else:
                        continue
                    seen.add(oid)
                    pre_keep_ids.append(oid)
                    pre_keep_rows.append(vec_row)
                if len(pre_keep_ids) > self.max_rows:
                    pre_keep_ids = pre_keep_ids[-self.max_rows :]
                    pre_keep_rows = pre_keep_rows[-self.max_rows :]

                db_keep_ids: list[str] = []
                db_keep_idx: list[int] = []
                rem = self.max_rows - len(pre_keep_ids)
                if rem > 0:
                    for idx_db, oid in enumerate(db_ids):
                        if oid in seen:
                            continue
                        seen.add(oid)
                        db_keep_ids.append(oid)
                        db_keep_idx.append(idx_db)
                        rem -= 1
                        if rem <= 0:
                            break
                db_keep_ids.reverse()
                db_keep_idx.reverse()

                final_ids = db_keep_ids + pre_keep_ids
                limit = len(final_ids)
                if limit == 0:
                    matrix = np.zeros((1, d), dtype=np.float32)
                else:
                    matrix = np.zeros((limit, d), dtype=np.float32)
                    offset = 0
                    if db_keep_idx:
                        if len(db_keep_idx) == len(db_ids) and db_mat.shape[0] == len(db_keep_idx):
                            matrix[: len(db_keep_idx)] = db_mat[::-1]
                        else:
                            matrix[: len(db_keep_idx)] = db_mat[db_keep_idx]
                        offset = len(db_keep_idx)
                    if pre_keep_rows:
                        matrix[offset:limit] = np.vstack(pre_keep_rows)

                entry["matrix"] = matrix
                entry["size"] = limit
                entry["ids"] = final_ids
                entry["id_to_idx"] = {oid: i for i, oid in enumerate(final_ids)}
                entry["alive"] = [True] * limit
                entry["_loaded"] = True
                entry["_pyvecs"] = []
            return

        # Pure-Python path (numpy unavailable): rows arrive newest-first.
        ids: list[str] = []
        vecs: list[list[float]] = []
        for owner_id, blob in rows:
            unit = embed.unpack_f32(blob, dim)
            if unit is None:
                continue
            ids.append(str(owner_id))
            vecs.append(unit)
        entry = self._entry(key)
        with entry["lock"]:
            # Pre-load upserts are authoritative: a SELECT may return a stale
            # BLOB for an id that was updated (and upserted) while fetchall was
            # in flight. Overwrite the snapshot entry for any such id so the
            # newer in-memory vector wins (oracle finding 3). Pre-loaded ids
            # are ALSO kept with priority so truncation evicts the oldest DB
            # rows, never a just-upserted row (oracle finding 2). Store rows in
            # oldest->newest order (reversed DB rows first, pre-load upserts in
            # write order after) so index 0 is always oldest (oracle #1).
            pre_size = entry["size"]
            pre_ids = list(entry.get("ids", [])[:pre_size])
            pre_vecs = list(entry.get("_pyvecs", [])[:pre_size])
            db_ids, db_vecs = ids, vecs
            pre_keep_ids: list[str] = []
            pre_keep_vecs: list[list[float]] = []
            seen = set()
            for oid, vec in zip(pre_ids, pre_vecs):
                if oid in seen:
                    continue
                seen.add(oid)
                pre_keep_ids.append(oid)
                pre_keep_vecs.append(vec)
            if len(pre_keep_ids) > self.max_rows:
                pre_keep_ids = pre_keep_ids[-self.max_rows :]
                pre_keep_vecs = pre_keep_vecs[-self.max_rows :]

            db_keep_ids: list[str] = []
            db_keep_vecs: list[list[float]] = []
            rem = self.max_rows - len(pre_keep_ids)
            if rem > 0:
                for oid, vec in zip(db_ids, db_vecs):
                    if oid in seen:
                        # Stale DB snapshot for an id whose newer vector was
                        # upserted before load: keep the upserted value.
                        continue
                    seen.add(oid)
                    db_keep_ids.append(oid)
                    db_keep_vecs.append(vec)
                    rem -= 1
                    if rem <= 0:
                        break
            db_keep_ids.reverse()
            db_keep_vecs.reverse()

            ids = db_keep_ids + pre_keep_ids
            vecs = db_keep_vecs + pre_keep_vecs
            limit = len(vecs)
            entry["matrix"] = None
            entry["size"] = limit
            entry["ids"] = ids
            entry["id_to_idx"] = {oid: i for i, oid in enumerate(ids)}
            entry["alive"] = [True] * limit
            entry["_loaded"] = True
            # Keep unit vectors alongside ids for the numpy-free dot-product
            # path (``search_top_k`` reads this snapshot under the lock).
            entry["_pyvecs"] = vecs

    def search_top_k(self, key: tuple, q_vec: list[float], k: int = 16, conn=None) -> list[tuple[str, float]]:
        """Return ``[(owner_id, cosine)]`` for the top-k rows of a key."""
        entry = self._entry(key)
        # A cache entry may have been created by an incremental upsert BEFORE
        # the first recall; it is only a partial view until loaded from db.
        with entry["lock"]:
            # Never infer 'loaded' from size>0: an upsert before the first
            # recall raises size while the db still holds older, unseen rows.
            loaded = bool(entry.get("_loaded", False))
        if not loaded:
            self._load_from_db(key, conn=conn)
        np = _get_np()
        if np is not None:
            # Zero-copy immutable snapshot reference INSIDE the lock; gemm OUTSIDE.
            # Writers overwrite in-place when active_readers == 0 and COW-copy
            # only while at least one reader holds an external matrix view.
            with entry["lock"]:
                size = entry["size"]
                mat = entry["matrix"]
                ids = entry["ids"][:size] if size else []
                acquired = size > 0 and k > 0
                if acquired:
                    entry["active_readers"] += 1
            if not acquired:
                return []
            try:
                if mat is None:
                    return []
                scores = mat[:size] @ np.asarray(q_vec, dtype=np.float32)
                if size > k:
                    top_idx = np.argpartition(scores, -k)[-k:]
                    order = top_idx[np.argsort(-scores[top_idx])]
                else:
                    order = np.argsort(-scores)
                return [(ids[int(i)], float(min(1.0, max(-1.0, float(scores[int(i)]))))) for i in order]
            finally:
                with entry["lock"]:
                    entry["active_readers"] -= 1
        # Pure Python fallback: dot product on a SNAPSHOT of the normalised
        # unit vectors, taken under the lock (no shared list mutation).
        with entry["lock"]:
            ids = list(entry["ids"][: entry["size"]])
            rows = list(entry.get("_pyvecs", [])[: entry["size"]])
        if not ids or k <= 0:
            return []
        scored = []
        mul = operator.mul
        isfinite = math.isfinite
        for owner_id, vec in zip(ids, rows):
            score = sum(map(mul, q_vec, vec))
            if not isfinite(score):
                continue
            scored.append((owner_id, min(1.0, max(-1.0, score))))
        scored.sort(key=lambda t: -t[1])
        return scored[:k]

    def upsert_embedding(self, key: tuple, owner_id: str, vec: list[float]) -> None:
        """Append or replace one normalised vector in the cache (under lock)."""
        unit = embed.l2_normalize(vec)
        dim = int(key[3])
        if unit is None or len(unit) != dim:
            return
        entry = self._entry(key)
        np = _get_np()
        with entry["lock"]:
            ids = entry["ids"]
            id_to_idx = entry.get("id_to_idx")
            if id_to_idx is None or len(id_to_idx) != len(ids):
                id_to_idx = {oid: i for i, oid in enumerate(ids)}
                entry["id_to_idx"] = id_to_idx
            idx = id_to_idx.get(owner_id)
            is_overwrite = idx is not None
            evicted = False
            drop = 0
            if not is_overwrite:
                if len(ids) >= self.max_rows:
                    evicted = True
                    drop = min(
                        len(ids),
                        max(len(ids) - self.max_rows + 1, max(1, self.max_rows // 10)),
                    )
                    ids = ids[drop:]
                    entry["ids"] = ids
                    id_to_idx = {oid: i for i, oid in enumerate(ids)}
                    entry["id_to_idx"] = id_to_idx
                    entry["alive"] = entry["alive"][drop:]
                idx = len(ids)
                ids.append(owner_id)
                id_to_idx[owner_id] = idx
            if evicted:
                keep = len(ids) - 1
                if np is None:
                    pyvecs = entry["_pyvecs"][drop:]
                    pyvecs.append(unit)
                    entry["_pyvecs"] = pyvecs
                else:
                    entry["_pyvecs"] = []
                    matrix = entry["matrix"]
                    unit_arr = np.asarray(unit, dtype=np.float32)
                    need_new = (
                        matrix is None
                        or entry["active_readers"] > 0
                        or matrix.shape[0] > self.max_rows
                        or keep + 1 > matrix.shape[0]
                    )
                    if need_new:
                        cap = min(self.max_rows, max(64, int(len(ids) * 2) + 1))
                        new_mat = np.zeros((cap, dim), dtype=np.float32)
                        if matrix is not None and keep > 0:
                            old_valid = min(keep, matrix.shape[0] - drop)
                            if old_valid > 0:
                                new_mat[:old_valid] = matrix[drop : drop + old_valid]
                        new_mat[keep] = unit_arr
                        entry["matrix"] = new_mat
                    else:
                        if keep > 0:
                            matrix[:keep] = matrix[drop : drop + keep].copy()
                        matrix[keep] = unit_arr
            elif np is None:
                pyvecs = entry["_pyvecs"]  # dict subscript, never getattr(dict)
                if idx < len(pyvecs):
                    pyvecs[idx] = unit
                else:
                    pyvecs.append(unit)
            else:
                entry["_pyvecs"] = []
                matrix = entry["matrix"]
                unit_arr = np.asarray(unit, dtype=np.float32)
                if matrix is None or idx >= matrix.shape[0]:
                    # Grow by 2x under the lock (capped at max_rows); never resize
                    # in place while another thread might hold a view.
                    cap = min(self.max_rows, max(64, int(len(ids) * 2) + 1))
                    new = np.zeros((cap, dim), dtype=np.float32)
                    if matrix is not None and entry["size"]:
                        copy_rows = min(entry["size"], cap)
                        new[:copy_rows] = matrix[:copy_rows]
                    new[idx] = unit_arr
                    entry["matrix"] = new
                elif is_overwrite and idx < entry["size"]:
                    if entry["active_readers"] > 0:
                        # Copy-on-Write only while at least one reader holds a
                        # snapshot view, keeping its lock-free read consistent.
                        new_mat = matrix.copy()
                        new_mat[idx] = unit_arr
                        entry["matrix"] = new_mat
                    else:
                        # Zero concurrent readers: O(dim) in-place overwrite.
                        matrix[idx] = unit_arr
                else:
                    # Append into unused slot >= entry["size"]; readers only slice
                    # mat[:size], so this write never races with search_top_k.
                    matrix[idx] = unit_arr
            # size MUST match len(ids) in BOTH numpy and pure-Python paths so
            # search_top_k and subsequent evictions stay aligned with ids.
            entry["size"] = len(ids)
            if idx >= len(entry["alive"]):
                entry["alive"].append(True)
            else:
                entry["alive"][idx] = True


# ---------------------------------------------------------------------------
# Pure-Python bounded cosine search (no numpy; candidate pool explicitly given)
# ---------------------------------------------------------------------------
def python_cosine_top_k(
    q_vec: list[float], owner_ids: list[str], blobs: list[bytes], dim: int, k: int = 16
) -> list[tuple[str, float]]:
    """Bounded pure-Python cosine over an explicit candidate pool."""
    if not owner_ids or k <= 0:
        return []
    scored: list[tuple[str, float]] = []
    mul = operator.mul
    unpack = embed.unpack_f32_fast
    isfinite = math.isfinite
    for owner_id, blob in zip(owner_ids, blobs):
        vec = unpack(blob, dim)
        if vec is None:
            continue
        score = sum(map(mul, q_vec, vec))
        if not isfinite(score):
            continue
        scored.append((str(owner_id), min(1.0, max(-1.0, score))))
    scored.sort(key=lambda t: -t[1])
    return scored[:k]


def python_candidates(
    conn, model: str, dim: int, explicit_ids: list[str] | None = None,
    limit: int = 512, owner_type: str | None = None,
) -> tuple[list[str], list[bytes]]:
    """Gather ``explicit_ids UNION newest `limit``` same-model vectors.

    When ``owner_type`` is given, both the bounded scan and the explicit-id
    lookups are restricted to that owner type so turn and media vectors never
    leak into one another's candidate pool.
    """
    where = "WHERE model = ? AND dim = ?"
    args: list = [model, int(dim)]
    if owner_type:
        where += " AND owner_type = ?"
        args.append(owner_type)
    rows = conn.execute(
        "SELECT owner_id, vec FROM embeddings " + where +
        " ORDER BY created DESC LIMIT ?",
        tuple(args) + (int(limit),),
    ).fetchall()
    ids: list[str] = []
    blobs: list[bytes] = []
    seen: set[str] = set()
    for owner_id, blob in rows:
        key = str(owner_id)
        if key not in seen:
            ids.append(key)
            blobs.append(bytes(blob))
            seen.add(key)
    for oid in explicit_ids or []:
        key = str(oid)
        if key in seen:
            continue
        explicit_where = "owner_id = ? AND model = ? AND dim = ?"
        explicit_args: list = [key, model, int(dim)]
        if owner_type:
            explicit_where += " AND owner_type = ?"
            explicit_args.append(owner_type)
        row = conn.execute(
            "SELECT vec FROM embeddings WHERE " + explicit_where + " LIMIT 1",
            tuple(explicit_args),
        ).fetchone()
        if row:
            ids.append(key)
            blobs.append(bytes(row[0]))
            seen.add(key)
    return ids, blobs


# ---------------------------------------------------------------------------
# Process-wide cache registry (module-level invalidate / incremental upsert)
# ---------------------------------------------------------------------------
_all_caches_lock = threading.Lock()
_all_caches: "weakref.WeakSet[VectorIndexCache]" = weakref.WeakSet()


def invalidate_cache(db_path: str | None = None) -> None:
    """Drop every live cache (optionally only those for one db).

    Called after forget / wipe / teardown so deleted rows can never survive in
    an in-memory matrix (persistent-memory red line 1 & 3).
    """
    with _all_caches_lock:
        caches = list(_all_caches)
    for cache in caches:
        cache.invalidate_cache(db_path=db_path)


def upsert_embedding(key: tuple, owner_id: str, vec: list[float]) -> None:
    """Incrementally push one vector into every registered cache for ``key``."""
    with _all_caches_lock:
        caches = list(_all_caches)
    for cache in caches:
        cache.upsert_embedding(key, owner_id, vec)


# ---------------------------------------------------------------------------
# Reindex controller: one row per transaction, rate-limited, interruptible
# ---------------------------------------------------------------------------
# Set by memory.teardown_memory() before stopping jobs; the async ingest
# worker checks it via memory._vector_stopped() before starting any embed I/O.
_shutdown = False

_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()


def _db_key(db_path: str) -> str:
    return os.path.abspath(db_path)


def stop_all_reindex_jobs(timeout_s: float = 5.0, timeout: float | None = None) -> bool:
    """Signal every job to stop and JOIN each thread before connections close.

    Returns True only when every in-flight job thread actually exited inside
    the join window. ``teardown_memory`` closes SQLite connections ONLY when
    this is True (oracle O-3); a still-running thread is left to the OS.
    ``timeout`` is accepted as an alias of ``timeout_s``.
    """
    if timeout is not None:
        timeout_s = float(timeout)
    with _jobs_lock:
        jobs = list(_jobs.values())
    for job in jobs:
        job["stop"].set()
    all_stopped = True
    for job in jobs:
        thread = job.get("thread")
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            # Never close connections while a job still holds one; on timeout
            # we simply leave the in-flight thread to the OS at process exit.
            thread.join(timeout=timeout_s)
            if thread.is_alive():
                all_stopped = False
    return all_stopped


def stop_reindex(db_path: str | None = None) -> dict:
    """Signal one (or all) reindex jobs to stop."""
    key = _db_key(db_path or store.db_path_for_instance())
    with _jobs_lock:
        jobs = [_jobs.get(key)] if key in _jobs else list(_jobs.values())
    for job in jobs:
        if job:
            job["stop"].set()
    return {"stopping": True}


def get_reindex_status(db_path: str | None = None) -> dict:
    key = _db_key(db_path or store.db_path_for_instance())
    with _jobs_lock:
        job = _jobs.get(key)
    if not job:
        return {"running": False, "processed": 0, "total": 0, "stopped": False}
    return {
        "running": job.get("thread") is not None and job["thread"].is_alive(),
        "processed": job.get("processed", 0),
        "total": job.get("total", 0),
        "stopped": job["stop"].is_set(),
    }


def _missing_rows(conn, model: str, dim: int) -> list[tuple[str, str]]:
    """Return ``[(owner_type, owner_id)]`` for turns/media missing this vector."""
    rows = conn.execute(
        "SELECT 'turn' AS t, CAST(id AS TEXT) AS oid, user_text AS txt FROM turns "
        "UNION ALL SELECT 'media', sha256, '' FROM media WHERE kind = 'image'"
    ).fetchall()
    missing = []
    for owner_type, owner_id, _txt in rows:
        row = conn.execute(
            "SELECT 1 FROM embeddings WHERE owner_type = ? AND owner_id = ? "
            "AND model = ? AND dim = ?",
            (owner_type, owner_id, model, int(dim)),
        ).fetchone()
        if not row:
            missing.append((owner_type, owner_id))
    return missing


def run_reindex_sync(
    db_path: str | None = None,
    stop_event: threading.Event | None = None,
    rate_limit_s: float = 0.0,
    progress: dict | None = None,
) -> dict:
    """Recompute missing vectors; one row per transaction, interruptible.

    Returns ``{processed, total, interrupted}``. Never raises on per-row
    failures: a bad row is skipped with a WARNING and reindex continues.
    """
    db_path = os.path.abspath(db_path or store.db_path_for_instance())
    provider = getattr(config, "embed_provider", "none")
    embedder = embed.get_embedder()
    model = embedder.model_id
    dim = embedder.dim
    if provider == "none" or not model or dim <= 0:
        return {"processed": 0, "total": 0, "interrupted": False, "skipped": True}
    conn = store.get_connection(db_path)
    try:
        missing = _missing_rows(conn, model, dim)
    except sqlite3.Error as e:
        logger.warning("reindex scan failed: %s", type(e).__name__)
        return {"processed": 0, "total": 0, "interrupted": True}
    total = len(missing)
    processed = 0
    interrupted = False
    for idx, (owner_type, owner_id) in enumerate(missing):
        # Shutdown and daily budget are checked BEFORE any network request:
        # a spent budget stops reindex exactly where the recall path stops.
        if _shutdown or (stop_event is not None and stop_event.is_set()):
            interrupted = True
            break
        try:
            if not embed.can_spend_tokens(conn):
                interrupted = True
                break
        except sqlite3.Error:
            # Budget table unreadable -> degrade conservatively (stop) rather
            # than blow through the daily cap on the most expensive path.
            interrupted = True
            break
        if rate_limit_s > 0 and idx:
            time.sleep(rate_limit_s)
        if _shutdown or (stop_event is not None and stop_event.is_set()):
            interrupted = True
            break
        try:
            if owner_type == "turn":
                row = conn.execute(
                    "SELECT user_text, reply_text FROM turns WHERE id = ?", (int(owner_id),)
                ).fetchone()
                if not row:
                    continue
                text = f"{row[0]}\n{row[1]}"[:_TEXT_CAP]
                vec = (embedder.embed_text([text]) or [None])[0]
            else:
                media_dir = os.path.join(os.path.dirname(db_path), "media")
                row = conn.execute(
                    "SELECT rel_path, mime FROM media WHERE sha256 = ?", (owner_id,)
                ).fetchone()
                if not row or not row[0] or not embedder.supports_image:
                    continue
                vec = embedder.embed_image(os.path.join(media_dir, row[0]), row[1] or "")
            blob = embed.pack_f32(vec, dim) if vec else None
            if blob is not None:
                # ONE row per transaction (oracle O-7): never hold a write
                # lock across the network request or a batch of rows.
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        "INSERT OR REPLACE INTO embeddings"
                        "(owner_type, owner_id, model, dim, vec, created) VALUES(?,?,?,?,?,?)",
                        (owner_type, owner_id, model, int(dim), blob, time.time()),
                    )
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
                # Make the freshly written vector visible to an ALREADY-LOADED
                # hot cache in this process (reviewer #5 / oracle O-3): without
                # this, recall keeps using its old matrix until restart.
                upsert_embedding((db_path, owner_type, model, int(dim)), owner_id, vec)
            processed += 1
        except Exception as e:
            logger.warning("reindex row failed: %s", type(e).__name__)
        if progress is not None:
            progress["processed"] = processed
            progress["total"] = total
    return {"processed": processed, "total": total, "interrupted": interrupted}


_TEXT_CAP = 8192


def start_reindex(
    db_path: str | None = None, rate_limit_s: float = 0.0
) -> dict:
    """Start a background reindex job (idempotent while one is running)."""
    key = _db_key(db_path or store.db_path_for_instance())
    # All admission checks + the full job registration happen under ONE lock,
    # so stop_all_reindex_jobs cannot miss a just-created thread (reviewer #5).
    with _jobs_lock:
        existing = _jobs.get(key)
        if existing and existing.get("thread") and existing["thread"].is_alive():
            return {"started": False, "already_running": True}
        if _shutdown or getattr(config, "embed_provider", "none") == "none":
            return {"started": False, "skipped": True}
        stop = threading.Event()
        job = {"stop": stop, "thread": None, "processed": 0, "total": 0}
        thread = threading.Thread(
            target=lambda: _reindex_runner(key, stop, rate_limit_s, job),
            name=f"wcb-reindex-{key[-8:]}", daemon=True,
        )
        job["thread"] = thread  # assigned INSIDE the lock (reviewer #5)
        _jobs[key] = job
    thread.start()
    return {"started": True}


def _reindex_runner(key: str, stop: threading.Event, rate_limit_s: float,
                    job: dict) -> None:
    try:
        job["thread"] = threading.current_thread()
        result = run_reindex_sync(
            db_path=key, stop_event=stop, rate_limit_s=rate_limit_s, progress=job
        )
        job["processed"] = result.get("processed", 0)
        job["total"] = result.get("total", 0)
    except Exception as e:
        logger.warning("reindex worker failed: %s", type(e).__name__)
    finally:
        store.close_thread_connections()
