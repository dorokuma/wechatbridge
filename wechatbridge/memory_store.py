"""L2.5 persistent-memory SQLite store (v1.18.0).

Only depends on ``config`` + stdlib ``sqlite3`` + Pillow, keeping the import DAG
acyclic (``security`` is deliberately NOT imported here; callers validate media
against credentials before handing a path to :func:`archive_media`).

Design invariants honoured here:

* Per-thread WAL connections via ``threading.local()``. Connections are never
  shared across threads; a module registry lets teardown close them all.
* ``PRAGMA user_version`` forward migration (schema v1); higher versions are
  never downgraded or clobbered.
* FTS5 ``trigram`` capability probe with a one-shot WARNING and ``LIKE``
  fallback at query time (no FTS DDL when unavailable).
* Pillow 64-bit dHash (16 lowercase hex chars) + Hamming distance.
* Atomic streaming media archive (temp 0600 + ``os.replace``; NEVER ``os.link``
  so ``st_nlink == 1``) and a 2 GB LRU eviction that keeps metadata/dhash.
* ``create_snapshot`` via ``VACUUM INTO`` -> single file, no WAL sidecars.
* Monotonic ``epoch``; ``wipe_memory`` clears rows only, never the db file and
  never the epoch (avoids cross-thread ``ProgrammingError`` and epoch rollback).
"""

from __future__ import annotations

import hashlib
import logging
import os
import secrets
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
from collections import OrderedDict

from .config import config

try:  # Pillow is an existing project dependency; keep import failure soft.
    from PIL import Image, ImageOps
except ImportError:  # pragma: no cover - exercised only on broken installs
    Image = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]

logger = logging.getLogger("wechatbridge.memory.store")

SCHEMA_VERSION = 2
_MAX_CONNS_PER_THREAD = 4

_tls = threading.local()
_registry_lock = threading.Lock()
_registry: dict[int, sqlite3.Connection] = {}
_migration_locks: dict[str, threading.Lock] = {}
_migration_locks_guard = threading.Lock()
# Paths whose schema/FTS migration has completed in this process, guarded by
# the per-path _migration_lock. Cleared by close_all_memory_connections() so a
# db rebuilt/replaced out-of-band is re-migrated. This keeps the many
# asyncio.to_thread threads that first open a healthy db from each repeating
# migration (and contending on the FTS write lock).
_migrated_paths: set[str] = set()

# Monotonic connection generation: close_all_memory_connections() bumps it so
# every other thread's cached per-thread slots are deemed stale and rebuilt on
# next use. Without this, a thread handed a connection that was closed by
# teardown would raise ProgrammingError on its next statement.
_conn_generation = 0
_conn_generation_lock = threading.Lock()

# Process-wide monotonic epoch floor, keyed by the ABSOLUTE db path (never by
# instance name: two instances may share a process but must never share a
# floor). Set synchronously by the serial worker on /new|/clear so the very
# next message (recall + ingest in other threads) already sees the new epoch
# even if the async db write lagged or was dropped. NEVER persisted;
# setup_memory() seeds it from meta['epoch'] when the db already exists.
_epoch_floor_lock = threading.Lock()
_epoch_floors: dict[str, int] = {}

_FTS_TRIGRAM_AVAILABLE: bool | None = None
_fts_warned = False


# ---------------------------------------------------------------------------
# FTS5 + trigram capability probe
# ---------------------------------------------------------------------------
def probe_fts5_trigram() -> bool:
    """Return True iff this SQLite build supports FTS5 with the trigram tokenizer.

    Warns at most once process-wide when unavailable and degrades to ``LIKE``.
    """
    global _FTS_TRIGRAM_AVAILABLE, _fts_warned
    if _FTS_TRIGRAM_AVAILABLE is not None:
        return _FTS_TRIGRAM_AVAILABLE
    try:
        c = sqlite3.connect(":memory:")
        try:
            c.execute("CREATE VIRTUAL TABLE temp._fts_probe USING fts5(x, tokenize='trigram')")
            c.execute("INSERT INTO _fts_probe(x) VALUES ('你好世界abc')")
            c.execute("SELECT rowid FROM _fts_probe WHERE _fts_probe MATCH ?", ('"你好世"',)).fetchone()
        finally:
            c.close()
        _FTS_TRIGRAM_AVAILABLE = True
        return True
    except sqlite3.OperationalError:
        _FTS_TRIGRAM_AVAILABLE = False
        if not _fts_warned:
            _fts_warned = True
            logger.warning(
                "FTS5 trigram unavailable (sqlite=%s); memory recall degrades to LIKE",
                sqlite3.sqlite_version,
            )
        return False


def fts_trigram_available() -> bool:
    return probe_fts5_trigram()


# ---------------------------------------------------------------------------
# Per-thread connection management
# ---------------------------------------------------------------------------
def _thread_conns() -> OrderedDict:
    with _conn_generation_lock:
        gen = _conn_generation
    slots = getattr(_tls, "conns", None)
    if slots is None or getattr(_tls, "conn_gen", -1) != gen:
        # Either first use in this thread, or teardown closed every connection
        # (generation advanced) -> discard the stale slots before reuse.
        slots = OrderedDict()
        _tls.conns = slots
        _tls.conn_gen = gen
    return slots


def _registry_add(conn: sqlite3.Connection) -> None:
    with _registry_lock:
        _registry[id(conn)] = conn


def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(
        db_path, timeout=5.0, isolation_level=None, check_same_thread=False
    )
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA temp_store=MEMORY")
    _registry_add(conn)
    return conn


def get_connection(db_path: str | None = None) -> sqlite3.Connection:
    """Return this thread's connection for *db_path* (created + migrated once).

    ``db_path=None`` ALWAYS resolves the current instance path at call time —
    there is no thread-local ``current_db`` that could leak a previous
    instance's connection across a hot reload.
    """
    if db_path is None:
        db_path = db_path_for_instance()
    abs_path = os.path.abspath(db_path)
    slots = _thread_conns()
    conn = slots.get(abs_path)
    if conn is not None:
        return conn
    # Capture THIS connection's generation from the thread-local that
    # _thread_conns() just synchronized under _conn_generation_lock. If
    # close_all_memory_connections() tears down while _connect() runs below,
    # the global generation advances but this snapshot stays stale, so
    # _mark_migrated() refuses to publish the now-dead connection as migrated.
    conn_gen = getattr(_tls, "conn_gen", 0)
    conn = _connect(abs_path)
    slots[abs_path] = conn
    # Evict the least-recently-used connection if this thread holds too many.
    while len(slots) > _MAX_CONNS_PER_THREAD:
        _old_path, old_conn = slots.popitem(last=False)
        try:
            old_conn.close()
        except Exception:
            pass
        with _registry_lock:
            _registry.pop(id(old_conn), None)
    # Check migration status AFTER connect + LRU registration, not before:
    # a torn-down path must be re-migrated by the freshly opened connection.
    # _migrate() double-checks under the per-path lock so racing first-open
    # threads migrate it exactly once.
    if not _is_migrated(abs_path):
        _migrate(conn, abs_path, start_gen=conn_gen)
    return conn


def close_thread_connections() -> None:
    """Close and deregister all SQLite connections cached for the current thread.

    Short-lived worker threads (e.g. ``_reindex_runner``) call this in their
    ``finally`` block so finished threads never leak connections or WAL fds in
    ``_registry``.
    """
    slots = getattr(_tls, "conns", None)
    if not slots:
        return
    conns = list(slots.values())
    slots.clear()
    with _registry_lock:
        for conn in conns:
            _registry.pop(id(conn), None)
    for conn in conns:
        try:
            conn.close()
        except Exception:
            pass


def close_all_memory_connections() -> None:
    """Close every registered connection (used by teardown / tests).

    Advances the global generation so OTHER threads' cached slots are also
    invalidated on their next ``_thread_conns()`` call (not just this thread).
    """
    global _conn_generation
    with _registry_lock:
        conns = list(_registry.values())
        _registry.clear()
    # Pair the generation bump with the migrated-path wipe in ONE double-lock
    # critical section, using the SAME lock order as _mark_migrated()
    # (_conn_generation_lock -> _migration_locks_guard). Splitting the two
    # guards let a migration observe a bumped generation with still-cached
    # migrated paths (or vice versa); an atomic pair cannot be half-observed.
    with _conn_generation_lock, _migration_locks_guard:
        _conn_generation += 1
        _migrated_paths.clear()
        new_gen = _conn_generation
    for conn in conns:
        try:
            conn.close()
        except Exception:
            pass
    slots = getattr(_tls, "conns", None)
    if slots is not None:
        slots.clear()
        _tls.conn_gen = new_gen


# ---------------------------------------------------------------------------
# Paths and schema
# ---------------------------------------------------------------------------
def memory_dir(instance: str | None = None) -> str:
    if instance is None:
        # Single source of truth: the config instance_path helper (which also
        # honours any patched ``config.instance`` at call time).
        return config.instance_path("memory")
    return os.path.join(
        os.path.expanduser("~"), ".local", "share", "wechatbridge", instance, "memory"
    )


def db_exists(instance: str | None = None) -> bool:
    """True iff the instance's memory.db file exists (no side effects)."""
    return os.path.isfile(db_path_for_instance(instance))


def db_path_for_instance(instance: str | None = None) -> str:
    return os.path.join(memory_dir(instance), "memory.db")


def ensure_memory_dirs(instance: str | None = None) -> str:
    """Create the 0700 memory dir + 0700 media subdir and return the memory dir."""
    base = memory_dir(instance)
    os.makedirs(base, exist_ok=True)
    os.chmod(base, 0o700)
    media_root = os.path.join(base, "media")
    os.makedirs(media_root, exist_ok=True)
    os.chmod(media_root, 0o700)
    return base


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    epoch INTEGER NOT NULL,
    backend TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    continued INTEGER NOT NULL DEFAULT 0,
    send_ok INTEGER,
    dedup_key TEXT UNIQUE,
    user_text TEXT NOT NULL DEFAULT '',
    reply_text TEXT NOT NULL DEFAULT '',
    artifacts_json TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_turns_epoch_ts ON turns(epoch, ts DESC);
CREATE INDEX IF NOT EXISTS idx_turns_ts ON turns(ts DESC);

CREATE TABLE IF NOT EXISTS media (
    sha256 TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    mime TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    rel_path TEXT NOT NULL DEFAULT '',
    original_name TEXT NOT NULL DEFAULT '',
    dhash TEXT NOT NULL DEFAULT '',
    first_seen REAL NOT NULL,
    last_used REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_media_kind_dhash ON media(kind) WHERE dhash != '';
CREATE INDEX IF NOT EXISTS idx_media_lru ON media(last_used ASC) WHERE rel_path != '';

CREATE TABLE IF NOT EXISTS turn_media (
    turn_id INTEGER NOT NULL REFERENCES turns(id) ON DELETE CASCADE,
    sha256 TEXT NOT NULL REFERENCES media(sha256) ON DELETE CASCADE,
    ord INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (turn_id, sha256)
);
CREATE INDEX IF NOT EXISTS idx_turn_media_sha256 ON turn_media(sha256);

CREATE TABLE IF NOT EXISTS embeddings (
    owner_type TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    model TEXT NOT NULL,
    dim INTEGER NOT NULL CHECK (dim > 0),
    vec BLOB NOT NULL,
    created REAL NOT NULL,
    PRIMARY KEY (owner_type, owner_id, model, dim)
);

CREATE INDEX IF NOT EXISTS idx_embeddings_model_dim_type
    ON embeddings(model, dim, owner_type, created DESC);

CREATE TABLE IF NOT EXISTS meta (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);
"""

# Applied on top of a v1 schema when migrating a v1.18.x production db to v2.
_SCHEMA_V2_MIGRATION_SQL = """
CREATE INDEX IF NOT EXISTS idx_embeddings_model_dim_type
    ON embeddings(model, dim, owner_type, created DESC);
"""

_FTS_DDL = """
CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts USING fts5(
    user_text, reply_text, content='turns', content_rowid='id', tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS turns_fts_ai AFTER INSERT ON turns BEGIN
    INSERT INTO turns_fts(rowid, user_text, reply_text) VALUES (new.id, new.user_text, new.reply_text);
END;
CREATE TRIGGER IF NOT EXISTS turns_fts_ad AFTER DELETE ON turns BEGIN
    INSERT INTO turns_fts(turns_fts, rowid, user_text, reply_text) VALUES ('delete', old.id, old.user_text, old.reply_text);
END;
CREATE TRIGGER IF NOT EXISTS turns_fts_au AFTER UPDATE ON turns BEGIN
    INSERT INTO turns_fts(turns_fts, rowid, user_text, reply_text) VALUES ('delete', old.id, old.user_text, old.reply_text);
    INSERT INTO turns_fts(rowid, user_text, reply_text) VALUES (new.id, new.user_text, new.reply_text);
END;
"""


def _migration_lock(abs_path: str) -> threading.Lock:
    with _migration_locks_guard:
        lock = _migration_locks.get(abs_path)
        if lock is None:
            lock = threading.Lock()
            _migration_locks[abs_path] = lock
        return lock


def _is_migrated(abs_path: str) -> bool:
    """True iff this process already finished migrating *abs_path*.

    Always read under ``_migration_locks_guard`` so both the get_connection()
    fast path and _migrate()'s double-check observe a consistent view.
    """
    with _migration_locks_guard:
        return abs_path in _migrated_paths


def _mark_migrated(abs_path: str, start_gen: int, fts_ok: bool) -> bool:
    """Record *abs_path* as migrated iff FTS succeeded and no teardown raced.

    ``start_gen`` is the connection generation captured at _migrate() entry;
    a mismatch means close_all_memory_connections() ran mid-migration and this
    connection is already stale, so it must NOT be published as healthy.
    Guarded by both locks so the generation check and the set insertion are
    atomic with respect to teardown and the fast-path readers.
    """
    with _conn_generation_lock, _migration_locks_guard:
        if not fts_ok or _conn_generation != start_gen:
            return False
        _migrated_paths.add(abs_path)
        return True


def _ensure_fts(conn: sqlite3.Connection) -> bool:
    """Ensure FTS5 DDL exists and the shadow index is healthy.

    Returns False if any DDL / self-heal step fails, so the caller must NOT
    publish the db as migrated and a later open retries. When the virtual
    table is created over a db that already has turns, rebuild the shadow
    index so history becomes searchable and DELETE triggers no longer raise
    "database disk image is malformed" (oracle M1/S2). A healthy db never
    pays for a full rebuild: the cheap docsize + integrity-check gate decides.
    """
    fts_ok = True
    if not probe_fts5_trigram():
        return fts_ok
    had_fts = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='turns_fts'"
    ).fetchone() is not None
    try:
        conn.executescript(_FTS_DDL)
    except sqlite3.OperationalError:
        fts_ok = False
    has_fts = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='turns_fts'"
    ).fetchone() is not None
    if not had_fts and has_fts:
        try:
            if conn.execute("SELECT 1 FROM turns LIMIT 1").fetchone():
                conn.execute("INSERT INTO turns_fts(turns_fts) VALUES('rebuild')")
        except sqlite3.Error:
            fts_ok = False
    elif had_fts and has_fts:
        # FTS already present: self-heal ONLY when a cheap check says the
        # shadow index is actually broken.
        #   (a) turns has rows but the shadow index is empty (O(1) docsize
        #       probe; catches a half-migrated db whose triggers never fired),
        #   (b) FTS5 'integrity-check' raises DatabaseError.
        try:
            turns_nonempty = (
                conn.execute("SELECT 1 FROM turns LIMIT 1").fetchone()
                is not None
            )
            shadow_empty = (
                conn.execute("SELECT 1 FROM turns_fts_docsize LIMIT 1").fetchone()
                is None
            )
            needs_rebuild = turns_nonempty and shadow_empty
            if not needs_rebuild:
                try:
                    conn.execute(
                        "INSERT INTO turns_fts(turns_fts) VALUES('integrity-check')"
                    )
                except sqlite3.DatabaseError:
                    needs_rebuild = True
            if needs_rebuild:
                conn.execute("INSERT INTO turns_fts(turns_fts) VALUES('rebuild')")
        except sqlite3.Error:
            fts_ok = False
    return fts_ok


def _migrate(
    conn: sqlite3.Connection, abs_path: str, start_gen: int | None = None
) -> None:
    # start_gen is normally captured by get_connection() BEFORE _connect() so
    # a teardown racing the connection open cannot be mistaken for a healthy
    # migration. Direct callers may omit it; fall back to a locked read.
    if start_gen is None:
        with _conn_generation_lock:
            start_gen = _conn_generation
    with _migration_lock(abs_path):
        # Real double-check: the unlocked get_connection() probe can go stale
        # while we waited on the per-path lock. Another thread may have
        # finished the migration (and its FTS DDL) in the meantime.
        if _is_migrated(abs_path):
            return
        ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if ver > SCHEMA_VERSION:
            logger.warning(
                "memory.db user_version=%d is newer than supported %d; leaving untouched",
                ver, SCHEMA_VERSION,
            )
            return
        # ver == 1: forward-migrate a v1.18.x production db. The embeddings
        # table already exists; only add the (model, dim, type) index. DDL
        # never drops or rewrites user rows.
        if ver == 1:
            conn.executescript(_SCHEMA_V2_MIGRATION_SQL)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            fts_ok = _ensure_fts(conn)
            _mark_migrated(abs_path, start_gen, fts_ok)
            return
        # ver == SCHEMA_VERSION (2): schema is current, but still run the FTS
        # self-heal so a half-migrated db recovers in this process rather than
        # waiting for a restart. Pass the result through to _mark_migrated.
        if ver == SCHEMA_VERSION:
            fts_ok = _ensure_fts(conn)
            _mark_migrated(abs_path, start_gen, fts_ok)
            return
        # ver == 0: create schema. executescript() issues an implicit COMMIT,
        # so group the DDL into single script strings rather than nesting an
        # explicit BEGIN around them. Seeding meta + user_version is idempotent
        # (INSERT OR IGNORE), so a concurrent creator cannot double-apply.
        conn.executescript(_SCHEMA_SQL)
        fts_ok = _ensure_fts(conn)
        conn.execute("INSERT OR IGNORE INTO meta(k, v) VALUES ('epoch', '1')")
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        # Mark this db migrated (covers both the ver==SCHEMA_VERSION and the
        # freshly-created ver==0 paths) so later openers — including the many
        # asyncio.to_thread threads — skip migration entirely. A failed FTS
        # DDL or a concurrent teardown leaves it un-migrated for a clean retry.
        _mark_migrated(abs_path, start_gen, fts_ok)


def init_db(db_path: str | None = None) -> str:
    """Ensure the memory directory + db exist and return the absolute db path."""
    if db_path is None:
        ensure_memory_dirs()
        db_path = db_path_for_instance()
    abs_path = os.path.abspath(db_path)
    parent = os.path.dirname(abs_path)
    os.makedirs(parent, exist_ok=True)
    os.chmod(parent, 0o700)
    conn = get_connection(abs_path)
    try:
        os.chmod(abs_path, 0o600)
    except OSError:
        pass
    return abs_path


# ---------------------------------------------------------------------------
# dHash (64-bit, stored as 16 lowercase hex chars)
# ---------------------------------------------------------------------------
def compute_image_dhash(path: str) -> str:
    """Compute a 64-bit difference hash of *path*, or "" on any failure."""
    if Image is None or ImageOps is None:
        return ""
    try:
        with Image.open(path) as im:
            im = ImageOps.exif_transpose(im)
            resample = getattr(getattr(Image, "Resampling", Image), "BILINEAR")
            gray = im.convert("L").resize((9, 8), resample=resample)
            px = gray.tobytes()
        bits = 0
        for r in range(8):
            base = r * 9
            for c in range(8):
                bits = (bits << 1) | (1 if px[base + c] > px[base + c + 1] else 0)
        return f"{bits:016x}"
    except Exception as e:  # OSError, ValueError, DecompressionBombError, ...
        logger.debug("dhash failed for %s: %s", path, type(e).__name__)
        return ""


def hamming_hex(a: str, b: str) -> int:
    """Hamming distance between two 16-hex-char hashes (64 or -1 on bad input)."""
    try:
        return (int(a, 16) ^ int(b, 16)).bit_count()
    except (ValueError, TypeError):
        return 64


def sha256_file(path: str, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Media archive (atomic streaming copy; NO hard links) + LRU eviction
# ---------------------------------------------------------------------------
def archive_media(
    src_path: str,
    media_dir: str,
    sha256: str | None = None,
    now: float | None = None,
) -> str | None:
    """Atomically archive *src_path* under ``media/<sha[:2]>/<sha>``.

    Returns the relative path (``"<sha[:2]>/<sha>"``) or None on failure.
    Uses a temp file + ``os.replace`` and NEVER ``os.link`` so the archived
    file keeps ``st_nlink == 1`` (existing artifact-send red line).
    """
    try:
        st = os.lstat(src_path)
        if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
            return None
        digest = sha256 or sha256_file(src_path)
        rel = f"{digest[:2]}/{digest}"
        dst = os.path.join(media_dir, rel)
        ddir = os.path.dirname(dst)
        if os.path.isfile(dst) and os.path.getsize(dst) == st.st_size:
            return rel
        os.makedirs(ddir, exist_ok=True)
        os.chmod(ddir, 0o700)
        tmp = os.path.join(ddir, f".tmp.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(6)}")
        src_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        dst_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        tmp_created = False
        try:
            rfd = os.open(src_path, src_flags)
            with os.fdopen(rfd, "rb") as rf:
                rst = os.fstat(rf.fileno())
                if not stat.S_ISREG(rst.st_mode):
                    return None
                wfd = os.open(tmp, dst_flags, 0o600)
                tmp_created = True
                with os.fdopen(wfd, "wb") as wf:
                    while True:
                        b = rf.read(1 << 20)
                        if not b:
                            break
                        wf.write(b)
            os.chmod(tmp, 0o600)
            os.replace(tmp, dst)
            tmp_created = False
        finally:
            if tmp_created:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        return rel
    except (OSError, ValueError):
        return None


def evict_media_lru(media_dir: str, conn: sqlite3.Connection | None = None) -> int:
    """Evict oldest disk copies until total size <= configured cap.

    Deletes only the on-disk file and clears ``rel_path``; the ``media`` row,
    ``dhash`` and ``turn_media`` links are preserved. Returns files evicted.
    """
    conn = conn or get_connection()
    cap_mb = int(getattr(config, "memory_media_max_mb", 2048) or 0)
    cap = cap_mb * 1024 * 1024
    try:
        total = int(conn.execute("SELECT COALESCE(SUM(size),0) FROM media WHERE rel_path != ''").fetchone()[0])
    except sqlite3.Error:
        return 0
    if total <= cap:
        return 0
    evicted = 0
    rows = conn.execute(
        "SELECT sha256, rel_path, size FROM media WHERE rel_path != '' "
        "ORDER BY last_used ASC, first_seen ASC"
    ).fetchall()
    for sha256, rel, db_size in rows:
        if total <= cap:
            break
        fpath = os.path.join(media_dir, rel)
        try:
            if os.path.isfile(fpath):
                os.unlink(fpath)
        except OSError:
            continue
        # Always decrement by the DB-recorded size (same basis as `total`), and
        # clear rel_path in the same statement, so `total` and the DB cannot
        # diverge when a disk file is missing (oracle/reviewer LRU finding).
        conn.execute("UPDATE media SET rel_path = '' WHERE sha256 = ?", (sha256,))
        total -= int(db_size or 0)
        evicted += 1
    return evicted


# ---------------------------------------------------------------------------
# Epoch / stats / CRUD
# ---------------------------------------------------------------------------
def get_meta(key: str, default: str = "", conn: sqlite3.Connection | None = None) -> str:
    conn = conn or get_connection()
    try:
        row = conn.execute("SELECT v FROM meta WHERE k = ?", (key,)).fetchone()
        return str(row[0]) if row else default
    except sqlite3.Error:
        return default


def set_meta(key: str, value: str, conn: sqlite3.Connection | None = None) -> None:
    conn = conn or get_connection()
    conn.execute(
        "INSERT OR REPLACE INTO meta(k, v) VALUES (?, ?)", (key, str(value))
    )


def _floor_key(conn: sqlite3.Connection | None = None) -> str:
    """Absolute db path used as the epoch-floor key (never an instance name)."""
    if conn is not None:
        try:
            rows = conn.execute("PRAGMA database_list").fetchall()
            for row in rows:
                # row = (seq, name, file); the main db is name == 'main'.
                if row[1] == "main" and row[2]:
                    return os.path.abspath(row[2])
        except sqlite3.Error:
            pass
    return os.path.abspath(db_path_for_instance())


def current_epoch(conn: sqlite3.Connection | None = None) -> int:
    """Monotonic epoch: max(persisted db epoch, in-process floor for THIS db)."""
    key = _floor_key(conn)
    with _epoch_floor_lock:
        floor = _epoch_floors.get(key, 0)
    return max(get_epoch(conn), floor)


def bump_epoch_floor(instance: str | None = None) -> int:
    """Advance the in-process epoch floor immediately (PURE memory, no SQLite I/O).

    The caller (synchronous post-run hook) must never open a db. If this is
    the first bump for a db, the floor starts from the best value already known
    in memory (0 -> treated as epoch 1 by callers); ``setup_memory`` seeds the
    persisted value in a worker thread at startup when the db exists.
    """
    key = _floor_key(None) if instance is None else os.path.abspath(
        db_path_for_instance(instance)
    )
    with _epoch_floor_lock:
        cur = _epoch_floors.get(key, 0)
        if cur <= 0:
            # Unset floor: the baseline epoch is 1 (a fresh db seeds meta.epoch
            # to 1), so the first boundary must advance to 2.
            cur = 1
        cur += 1
        _epoch_floors[key] = cur
        return cur


def seed_epoch_floor(db_path: str | None = None) -> None:
    """Initialise the floor from a persisted epoch (worker thread / db only).

    Called by ``setup_memory`` (already in ``asyncio.to_thread``) when the db
    already exists; never raises if the floor was advanced concurrently.
    """
    key = os.path.abspath(db_path or db_path_for_instance())
    persisted = get_epoch(get_connection(key))
    with _epoch_floor_lock:
        cur = _epoch_floors.get(key, 0)
        if persisted > cur:
            _epoch_floors[key] = persisted


def reset_epoch_floor(instance: str | None = None) -> None:
    key = os.path.abspath(db_path_for_instance(instance))
    with _epoch_floor_lock:
        _epoch_floors.pop(key, None)


def get_epoch(conn: sqlite3.Connection | None = None) -> int:
    conn = conn or get_connection()
    try:
        row = conn.execute("SELECT v FROM meta WHERE k = 'epoch'").fetchone()
        return int(row[0]) if row else 1
    except sqlite3.Error:
        return 1


def bump_epoch(conn: sqlite3.Connection | None = None) -> int:
    """Atomically increment and return the new monotonic epoch."""
    conn = conn or get_connection()
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = get_epoch(conn) + 1
        conn.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('epoch', ?)", (str(cur),))
        conn.execute("COMMIT")
        return cur
    except Exception:
        conn.execute("ROLLBACK")
        raise


def get_stats(conn: sqlite3.Connection | None = None) -> dict:
    conn = conn or get_connection()
    stats = {
        "turns": 0, "media": 0, "image_media": 0,
        "media_bytes": 0, "epoch": 1, "db_bytes": 0,
    }
    try:
        stats["turns"] = int(conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0])
        stats["media"] = int(conn.execute("SELECT COUNT(*) FROM media").fetchone()[0])
        stats["image_media"] = int(
            conn.execute("SELECT COUNT(*) FROM media WHERE kind = 'image'").fetchone()[0]
        )
        stats["media_bytes"] = int(conn.execute("SELECT COALESCE(SUM(size),0) FROM media WHERE rel_path != ''").fetchone()[0])
        stats["epoch"] = get_epoch(conn)
    except sqlite3.Error:
        pass
    return stats


def forget_turns(turn_ids: list[int], conn: sqlite3.Connection | None = None) -> int:
    """Delete turns by primary key (triggers cascade to FTS / turn_media)."""
    if not turn_ids:
        return 0
    conn = conn or get_connection()
    deleted = 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        for tid in turn_ids:
            tid = int(tid)
            cur = conn.execute("DELETE FROM turns WHERE id = ?", (tid,))
            deleted += cur.rowcount
            # embeddings.owner_id is polymorphic text with no FK cascade:
            # delete the turn's vectors in the SAME transaction.
            conn.execute(
                "DELETE FROM embeddings WHERE owner_type = 'turn' AND owner_id = ?",
                (str(tid),),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return deleted


def wipe_memory(conn: sqlite3.Connection | None = None) -> None:
    """Clear all memory rows (NOT the db file, NOT the epoch).

    Deletes ``turns`` / ``turn_media`` / ``media`` / ``embeddings`` in one
    transaction. The AFTER DELETE trigger on ``turns`` keeps the external
    content FTS index in sync — NEVER issue ``DELETE FROM turns_fts`` directly
    (that desynchronises the shadow index and raises "database disk image is
    malformed" on the next delete; oracle M1/S2). The media directory to clean
    on disk is derived from *conn*'s own db path, not the global instance.
    """
    conn = conn or get_connection()
    # Derive the media root from this connection's db file before deleting.
    db_file = ""
    try:
        for row in conn.execute("PRAGMA database_list").fetchall():
            if row[1] == "main" and row[2]:
                db_file = row[2]
                break
    except sqlite3.Error:
        pass
    conn.execute("BEGIN IMMEDIATE")
    try:
        for table in ("turn_media", "turns", "media", "embeddings"):
            conn.execute(f"DELETE FROM {table}")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    # Disk cleanup outside the transaction (best-effort).
    media_root = os.path.join(os.path.dirname(db_file), "media") if db_file else ""
    if media_root and os.path.isdir(media_root):
        for root, _dirs, files in os.walk(media_root):
            for fn in files:
                try:
                    os.unlink(os.path.join(root, fn))
                except OSError:
                    pass


# ---------------------------------------------------------------------------
# Single-file online snapshot (VACUUM INTO)
# ---------------------------------------------------------------------------
def create_snapshot(dst_path: str, src_path: str | None = None) -> str:
    """Write a consistent single-file snapshot of the WAL db to *dst_path*.

    Uses ``VACUUM INTO`` which produces a DELETE-journal db with no ``-wal`` /
    ``-shm`` sidecars. The snapshot is staged at ``<dst>.tmp.<pid>``, verified
    with ``PRAGMA quick_check == 'ok'`` and no sidecars, chmod 0600, then
    atomically ``os.replace``-d into place.
    """
    src = os.path.abspath(src_path or db_path_for_instance())
    if not os.path.isfile(src):
        raise FileNotFoundError(src)
    dst = os.path.abspath(dst_path)
    dst_dir = os.path.dirname(dst) or "."
    os.makedirs(dst_dir, exist_ok=True)
    tmpdir = tempfile.mkdtemp(prefix=".snapshot-", dir=dst_dir)
    os.chmod(tmpdir, 0o700)
    tmp = os.path.join(tmpdir, "memory.db.snapshot")
    try:
        conn = sqlite3.connect(src, timeout=30.0)
        try:
            conn.execute("VACUUM INTO ?", (tmp,))
        finally:
            conn.close()
        check = sqlite3.connect(tmp)
        try:
            result = check.execute("PRAGMA quick_check").fetchone()[0]
        finally:
            check.close()
        if result != "ok":
            raise sqlite3.DatabaseError(f"snapshot quick_check={result}")
        if os.path.exists(tmp + "-wal") or os.path.exists(tmp + "-shm"):
            raise sqlite3.DatabaseError("snapshot has WAL sidecars")
        os.chmod(tmp, 0o600)
        os.replace(tmp, dst)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return dst
