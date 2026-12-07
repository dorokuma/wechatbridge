"""Instance-scoped lightweight ``msg_id -> quoted summary`` index (v1.19.1).

Real iLink reference payloads often omit ``text_item`` / ``title`` and send
only ``ref_msg.message_item.msg_id`` (with ``type=0``).  This module maintains
a bounded, redacted, per-instance mapping persisted at
``config.instance_path("ref_index")`` (``ref_index.json``), independent of
``WECHATBRIDGE_MEMORY``.

Invariants:
- Hot reads hit the per-path in-memory ``OrderedDict`` in O(1) with zero disk I/O.
- Entries are truncated and scrubbed via ``security.redact_sensitive_text``
  before caching or persisting; INFO logs never emit message contents.
- Disk I/O uses ``0700`` parent dirs, ``0600`` ``O_EXCL|O_NOFOLLOW`` atomic
  temp writes + ``os.replace``, and ``O_RDONLY|O_NOFOLLOW`` + ``fstat`` reads
  with ``fd_owned`` single-close hygiene and silent degradation on any error.
"""

from __future__ import annotations

import json
import logging
import os
import stat
import threading
import uuid
from collections import OrderedDict
from collections.abc import Iterable

from . import config as _cfg_mod
from . import security
from .result import resolve_facade_attr
from .workspace import get_session_dir as _orig_get_session_dir

logger = logging.getLogger("wechatbridge")

MAX_ENTRIES = 2000
_MAX_STORE_TEXT_CHARS = 1500
_MAX_INDEX_FILE_BYTES = 16 * 1024 * 1024
_MAX_WRITE_BYTES = 12 * 1024 * 1024
_MAX_CACHED_BUCKETS = 64
_INDEX_FORMAT_VERSION = 1
_COMPACT_APPEND_THRESHOLD = 256

_ORIG_CONFIG = _cfg_mod.config
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)

_lock = threading.RLock()
_caches: "OrderedDict[str, OrderedDict[str, str]]" = OrderedDict()
_bucket_meta: dict[str, dict] = {}


def _current_config():
    cfg = _cfg_mod.config
    if cfg is not _ORIG_CONFIG:
        return cfg
    return resolve_facade_attr("wechatbridge.main", "config", cfg, _ORIG_CONFIG)


def _current_session_dir() -> str:
    try:
        getter = resolve_facade_attr(
            "wechatbridge.main",
            "get_session_dir",
            _orig_get_session_dir,
            _orig_get_session_dir,
        )
        return getter() or ""
    except Exception:
        return ""


def _index_path() -> str:
    return _current_config().instance_path("ref_index")


def _bucket_put(bucket_key: str, bucket: OrderedDict[str, str], meta: dict | None = None) -> None:
    _caches.pop(bucket_key, None)
    _caches[bucket_key] = bucket
    if meta is not None:
        _bucket_meta[bucket_key] = meta
    while len(_caches) > _MAX_CACHED_BUCKETS:
        evicted_key, _ = _caches.popitem(last=False)
        _bucket_meta.pop(evicted_key, None)


def _replay_pair(bucket: OrderedDict[str, str], item, cap: int) -> bool:
    if (
        isinstance(item, (list, tuple))
        and len(item) == 2
        and isinstance(item[0], str)
        and isinstance(item[1], str)
    ):
        k = item[0].strip()
        v = item[1].strip()
        if k and v:
            bucket.pop(k, None)
            bucket[k] = v
            while len(bucket) > cap:
                bucket.popitem(last=False)
        return True
    return False


def _load_bucket_with_meta(path: str, cap: int) -> tuple[OrderedDict[str, str] | None, bool, dict]:
    """Load bucket from *path*, returning ``(bucket, writable, meta)``.

    Supports legacy v1 snapshot JSON (``{"version":1,"entries":[...]}``) as well
    as hybrid v1 snapshot + incremental JSONL append lines (``[k, v]``).
    Missing, empty, non-UTF-8, or corrupt-first-line files yield
    ``(OrderedDict(), True, ...)`` so lookups degrade to ``""`` and the next
    write can self-heal.  A truncated trailing JSONL line (e.g. crash/power-loss)
    is ignored while keeping all preceding valid entries.  Oversized,
    non-regular, or unreadable files (``OSError`` / ``ELOOP``) yield
    ``(None, False, ...)`` so callers neither poison the hot cache nor overwrite
    the file on disk.
    """
    bucket: OrderedDict[str, str] = OrderedDict()
    default_meta = {"appends": 0, "disk_bytes": 0, "has_snapshot": False}
    fd = -1
    fd_owned = False
    try:
        fd = os.open(path, os.O_RDONLY | _NOFOLLOW)
        fd_owned = True
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, False, dict(default_meta)
        if st.st_size > _MAX_INDEX_FILE_BYTES:
            return None, False, dict(default_meta)
        if st.st_size <= 0:
            return bucket, True, dict(default_meta)
        with os.fdopen(fd, "rb", closefd=True) as f:
            fd_owned = False
            raw_bytes = f.read(_MAX_INDEX_FILE_BYTES + 1)
    except FileNotFoundError:
        return bucket, True, dict(default_meta)
    except OSError:
        return None, False, dict(default_meta)
    finally:
        if fd_owned and fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    if len(raw_bytes) > _MAX_INDEX_FILE_BYTES:
        return None, False, dict(default_meta)
    if not raw_bytes:
        return bucket, True, dict(default_meta)

    raw_lines = [ln for ln in raw_bytes.splitlines() if ln.strip()]
    if not raw_lines:
        return bucket, True, dict(default_meta)

    try:
        first_obj = json.loads(raw_lines[0].decode("utf-8"))
    except (UnicodeDecodeError, ValueError, TypeError):
        return bucket, True, dict(default_meta)

    if isinstance(first_obj, dict):
        if first_obj.get("version") != _INDEX_FORMAT_VERSION:
            return bucket, True, dict(default_meta)
        entries = first_obj.get("entries")
        if not isinstance(entries, list):
            return bucket, True, dict(default_meta)
        for item in entries:
            _replay_pair(bucket, item, cap)
    elif not _replay_pair(bucket, first_obj, cap):
        return bucket, True, dict(default_meta)

    trailing_corrupt = False
    last_idx = len(raw_lines) - 1
    for idx in range(1, len(raw_lines)):
        try:
            item = json.loads(raw_lines[idx].decode("utf-8"))
        except (UnicodeDecodeError, ValueError, TypeError):
            trailing_corrupt = True
            if idx == last_idx:
                break
            continue
        if not _replay_pair(bucket, item, cap) and idx == last_idx:
            trailing_corrupt = True

    meta = {
        "appends": len(raw_lines) - 1,
        "disk_bytes": len(raw_bytes),
        "has_snapshot": raw_bytes.endswith(b"\n") and not trailing_corrupt,
    }
    return bucket, True, meta


def _load_bucket_from_disk(path: str, cap: int) -> tuple[OrderedDict[str, str] | None, bool]:
    """Load bucket from *path*, returning ``(bucket, writable)``."""
    bucket, writable, _meta = _load_bucket_with_meta(path, cap)
    return bucket, writable


def _serialize_bucket_bounded(bucket: OrderedDict[str, str]) -> bytes:
    """Serialize *bucket* as compact UTF-8 JSON within ``_MAX_WRITE_BYTES``."""
    while True:
        payload = {
            "version": _INDEX_FORMAT_VERSION,
            "entries": [[k, v] for k, v in bucket.items()],
        }
        raw_bytes = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8") + b"\n"
        excess = len(raw_bytes) - _MAX_WRITE_BYTES
        if excess <= 0 or not bucket:
            return raw_bytes
        freed = 0
        while bucket and freed < excess:
            k, v = bucket.popitem(last=False)
            freed += len(
                json.dumps([k, v], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            ) + 1


def _write_snapshot_to_disk(path: str, bucket: OrderedDict[str, str]) -> int:
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path) or "."
    tmp_path = f"{abs_path}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    fd = -1
    fd_owned = False
    try:
        raw_bytes = _serialize_bucket_bounded(bucket)
        os.makedirs(parent, mode=0o700, exist_ok=True)
        os.chmod(parent, 0o700)
        fd = os.open(
            tmp_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW,
            0o600,
        )
        fd_owned = True
        with os.fdopen(fd, "wb", closefd=True) as f:
            fd_owned = False
            f.write(raw_bytes)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, abs_path)
        return len(raw_bytes)
    except Exception:
        logger.debug("ref_index persist failed (degraded)", exc_info=True)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        return -1
    finally:
        if fd_owned and fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _save_bucket_to_disk(path: str, bucket: OrderedDict[str, str]) -> bool:
    return _write_snapshot_to_disk(path, bucket) >= 0


def _append_entries_to_disk(
    path: str, append_bytes: bytes, expected_size: int,
) -> tuple[bool, bool, int]:
    """Append JSONL entries to *path* under ``O_NOFOLLOW`` + ``fstat`` check.

    Returns ``(ok, fallback_to_snapshot, new_disk_bytes)``.
    """
    abs_path = os.path.abspath(path)
    fd = -1
    fd_owned = False
    try:
        fd = os.open(abs_path, os.O_WRONLY | os.O_APPEND | _NOFOLLOW, 0o600)
        fd_owned = True
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_INDEX_FILE_BYTES:
            return False, False, 0
        if st.st_size != expected_size or (st.st_size + len(append_bytes)) > _MAX_WRITE_BYTES:
            return False, True, 0
        with os.fdopen(fd, "ab", closefd=True) as f:
            fd_owned = False
            f.write(append_bytes)
        return True, False, st.st_size + len(append_bytes)
    except FileNotFoundError:
        return False, True, 0
    except OSError:
        logger.debug("ref_index append failed (degraded)", exc_info=True)
        return False, False, 0
    finally:
        if fd_owned and fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _prepare_stored_text(text: str) -> str:
    raw = (text if isinstance(text, str) else str(text)).strip()
    if not raw:
        return ""
    if len(raw) > _MAX_STORE_TEXT_CHARS:
        raw = raw[:_MAX_STORE_TEXT_CHARS]
    session_dir = _current_session_dir()
    try:
        cleaned = security.redact_sensitive_text(raw, session_dir=session_dir)
    except Exception:
        logger.debug("ref_index redaction failed (dropped)", exc_info=True)
        return ""
    cleaned = cleaned.strip() if isinstance(cleaned, str) else ""
    if not cleaned:
        return ""
    if len(cleaned) > _MAX_STORE_TEXT_CHARS:
        cleaned = cleaned[:_MAX_STORE_TEXT_CHARS]
    return cleaned


def record_ref_messages(
    items: Iterable[tuple[str, str]],
    *,
    max_entries: int | None = None,
) -> bool:
    """Batch-record ``(msg_id, text)`` pairs in the active instance's bounded ref index."""
    prepared: list[tuple[str, str]] = []
    text_cache: dict[str, str] = {}
    for raw_mid, raw_text in items:
        if raw_mid is None or raw_text is None:
            continue
        mid = str(raw_mid).strip()
        if not mid:
            continue
        if isinstance(raw_text, str) and raw_text in text_cache:
            cleaned = text_cache[raw_text]
        else:
            cleaned = _prepare_stored_text(raw_text)
            if isinstance(raw_text, str):
                text_cache[raw_text] = cleaned
        if cleaned:
            prepared.append((mid, cleaned))
    if not prepared:
        return False

    raw_cap = MAX_ENTRIES if max_entries is None else max_entries
    cap = max(1, int(raw_cap))
    try:
        with _lock:
            path = _index_path()
            bucket_key = os.path.realpath(path)
            bucket = _caches.get(bucket_key)
            meta = _bucket_meta.get(bucket_key)
            if bucket is None or meta is None:
                loaded, writable, meta = _load_bucket_with_meta(path, cap)
                if not writable or loaded is None:
                    return False
                bucket = loaded

            for mid, cleaned in prepared:
                bucket.pop(mid, None)
                bucket[mid] = cleaned
                while len(bucket) > cap:
                    bucket.popitem(last=False)

            append_bytes = b"".join(
                (json.dumps([mid, cleaned], ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
                for mid, cleaned in prepared
            )
            can_append = (
                meta.get("has_snapshot", False)
                and (meta.get("appends", 0) + len(prepared)) < _COMPACT_APPEND_THRESHOLD
                and (meta.get("disk_bytes", 0) + len(append_bytes)) <= _MAX_WRITE_BYTES
            )
            persisted = False
            if can_append:
                ok, fallback, new_bytes = _append_entries_to_disk(
                    path, append_bytes, meta.get("disk_bytes", 0)
                )
                if ok:
                    meta["appends"] = meta.get("appends", 0) + len(prepared)
                    meta["disk_bytes"] = new_bytes
                    persisted = True
                elif not fallback:
                    return False
            if not persisted:
                written = _write_snapshot_to_disk(path, bucket)
                if written >= 0:
                    meta = {"appends": 0, "disk_bytes": written, "has_snapshot": True}
                    persisted = True
                else:
                    meta["has_snapshot"] = False
            _bucket_put(bucket_key, bucket, meta)
            return persisted
    except Exception:
        logger.debug("ref_index record failed (degraded)", exc_info=True)
        return False


def record_ref_message(msg_id: str, text: str, *, max_entries: int | None = None) -> bool:
    """Record ``msg_id -> text`` in the active instance's bounded ref index."""
    return record_ref_messages([(msg_id, text)], max_entries=max_entries)


def lookup_ref_message(msg_id: str) -> str:
    """Look up a previously recorded summary for *msg_id*, or ``""`` on miss."""
    if msg_id is None:
        return ""
    mid = str(msg_id).strip()
    if not mid:
        return ""
    try:
        with _lock:
            path = _index_path()
            bucket_key = os.path.realpath(path)
            bucket = _caches.get(bucket_key)
            if bucket is None:
                cap = max(1, int(MAX_ENTRIES))
                loaded, writable, meta = _load_bucket_with_meta(path, cap)
                if not writable or loaded is None:
                    return ""
                bucket = loaded
                _bucket_put(bucket_key, bucket, meta)
            else:
                _caches.move_to_end(bucket_key)
            return bucket.get(mid, "")
    except Exception:
        logger.debug("ref_index lookup failed (degraded)", exc_info=True)
        return ""


def clear_ref_index_cache() -> None:
    """Clear the in-memory hot cache (tests / instance reset)."""
    with _lock:
        _caches.clear()
        _bucket_meta.clear()
