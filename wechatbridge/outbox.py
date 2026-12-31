"""Durable outbox and latest-context-token plumbing for the single-user bridge.

L5 in the v1.17.0 refactor DAG: depends only on ``config``, ``result``,
``ilink`` and ``formatting``.  Extracted verbatim-in-behaviour from
``main.py`` in Commit 3; the *only* intentional behaviour changes are the
v2 sentinel disk state (S8/S7), the dirty-memory fallback (S9) and the
single-source token access (S10).

The bridge serves exactly ONE WeChat user.  iLink only accepts replies that
carry a context_token handed out with an inbound message, and that token
expires.  Two invariants protect against silent reply loss:
  1. ``_latest_context_token`` (owned by ``wechatbridge.main``, accessed here
     through ``sys.modules`` every time -- S10) always holds the newest
     inbound token; every send goes through ``send_to_user`` /
     ``send_media_to_user`` below, which prefer it.
  2. On TOKEN_INVALID with no fresher token, the payload is appended to a
     durable outbox and flushed with the next inbound token -- never dropped.

Disk format (v2): still a TOP-LEVEL LIST so an emergency rollback to an older
bridge (which reads a bare list) never loses a backlog.  When a partially
flushed batch must resume without re-sending the "补发 N 条" header, a leading
sentinel item ``{"kind": "__flush_state__", "header_sent": true}`` is written;
old readers ignore it via their normal ``kind`` filter, new readers strip it
and restore ``flush_header_sent``.  There is no ``flush_batch_total`` field:
the header count is recomputed from the remaining deliverable items on every
flush (S7).
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import stat
import sys
import threading
from collections import OrderedDict
from dataclasses import dataclass, field

from .config import config
from .formatting import split_message_chunks
from .ilink import ILinkClient, SendResult, send_succeeded
from .result import resolve_facade_attr
from .security import _redact_live_key

# No assertLogs("wechatbridge.main"/"wechatbridge.outbox") exists in the test
# suite; use the same root logger name as main.py so any root-level log
# assertion keeps working (and remains a strict child of "wechatbridge").
logger = logging.getLogger("wechatbridge")

# ---- Latest context token (S10: single source of truth in wechatbridge.main) --

# Fallback slots are used only when ``wechatbridge.main`` is not imported at
# all.  While main is loaded (the normal case) every read/write goes through
# ``sys.modules.get("wechatbridge.main")``; no module reference is cached and
# no local shadow copy is kept, so ``mock.patch.object(main, ...)`` is honoured.
_latest_context_token: str = ""
_last_inbound_user: str = ""


def _main_mod():
    """Return the live main module without caching the reference (S10)."""
    return sys.modules.get("wechatbridge.main")


def remember_context_token(token: str, from_user: str = "") -> None:
    """Track the newest inbound context_token (single-user bridge)."""
    mod = _main_mod()
    if mod is not None:
        if token:
            setattr(mod, "_latest_context_token", token)
        if from_user:
            setattr(mod, "_last_inbound_user", from_user)
        return
    global _latest_context_token, _last_inbound_user
    if token:
        _latest_context_token = token
    if from_user:
        _last_inbound_user = from_user


def get_latest_context_token() -> str:
    mod = _main_mod()
    if mod is not None:
        return getattr(mod, "_latest_context_token", "")
    return _latest_context_token


def reset_context_token() -> None:
    """Forget the tracked token (tests / process teardown)."""
    mod = _main_mod()
    if mod is not None:
        setattr(mod, "_latest_context_token", "")
        setattr(mod, "_last_inbound_user", "")
        return
    global _latest_context_token, _last_inbound_user
    _latest_context_token = ""
    _last_inbound_user = ""


def _get_last_inbound_user() -> str:
    mod = _main_mod()
    if mod is not None:
        return getattr(mod, "_last_inbound_user", "")
    return _last_inbound_user


# ---- Persistent outbox state ------------------------------------------------

_OUTBOX_TEXT = "text"
_OUTBOX_MEDIA = "media"
_FLUSH_SENTINEL_KIND = "__flush_state__"

# Serialises outbox mutation across the three public entry points.  It is
# NON-reentrant: it is acquired ONLY in ``send_to_user`` / ``send_media_to_user``
# enqueue branches and ``flush_pending_replies``.  Internal helpers
# (``_deliver_now``, ``_outbox_save_state``, ``_outbox_load_state``,
# ``_outbox_append``) never touch it (F6).
_outbox_lock = asyncio.Lock()

# Lightweight lock protecting the *synchronous* dirty-slot dict only.  It is a
# threading.RLock, not the asyncio lock, so it can never deadlock the worker.
_dirty_lock = threading.RLock()
_DIRTY_MAX = 16
_dirty_by_path: "OrderedDict[str, tuple[OutboxState, tuple | None]]" = OrderedDict()


@dataclass(slots=True)
class OutboxState:
    """In-memory representation of one outbox file."""

    items: list[dict] = field(default_factory=list)
    flush_header_sent: bool = False


def _dirty_get(path: str):
    with _dirty_lock:
        return _dirty_by_path.get(path)


def _dirty_put(path: str, state: OutboxState, sig) -> None:
    with _dirty_lock:
        _dirty_by_path.pop(path, None)
        _dirty_by_path[path] = (state, sig)
        while len(_dirty_by_path) > _DIRTY_MAX:
            _dirty_by_path.popitem(last=False)


def _dirty_pop(path: str) -> None:
    with _dirty_lock:
        _dirty_by_path.pop(path, None)


def _reset_outbox_state_for_tests() -> None:
    """Drop all in-memory dirty slots and fallback token slots."""
    global _latest_context_token, _last_inbound_user
    with _dirty_lock:
        _dirty_by_path.clear()
    _latest_context_token = ""
    _last_inbound_user = ""


def _disk_sig(path: str):
    """Return ``(st_mtime_ns, st_size)`` for *path*, or ``None`` if absent."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _outbox_load_state() -> OutboxState:
    """Read the outbox into an :class:`OutboxState`.

    A dirty slot wins while the on-disk signature is unchanged since the
    failed write; if an external writer changed the file, the stale slot is
    dropped and the disk is read instead (S9).
    """
    path = config.pending_reply_path
    abs_path = os.path.abspath(path)

    entry = _dirty_get(abs_path)
    if entry is not None:
        cached_state, cached_sig = entry
        if cached_sig == _disk_sig(path):
            return copy.deepcopy(cached_state)
        logger.warning("待发队列磁盘已被外部改写，丢弃内存兜底槽: %s", _redact_live_key(path))
        _dirty_pop(abs_path)

    state = OutboxState()
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                logger.warning("待发队列不是常规文件（视为空）: %s", path)
                return state
            with os.fdopen(fd, "r", encoding="utf-8") as f:
                fd = -1
                data = json.load(f)
        finally:
            if fd >= 0:
                os.close(fd)
    except FileNotFoundError:
        return state
    except (OSError, UnicodeError, json.JSONDecodeError) as e:
        logger.warning("待发队列读取失败（视为空）: %s", e)
        return state

    # v1 files (and v2 files with no pending header state) are bare lists.
    # A leading sentinel is the only v2 addition; everything else is a normal
    # text/media entry, so old readers can still consume the same file.
    if not isinstance(data, list):
        logger.warning("待发队列格式异常（视为空）: %s", type(data).__name__)
        return state
    raw_items = data
    if raw_items and isinstance(raw_items[0], dict) and raw_items[0].get("kind") == _FLUSH_SENTINEL_KIND:
        state.flush_header_sent = bool(raw_items[0].get("header_sent", False))
        raw_items = raw_items[1:]
    for entry_item in raw_items:
        if not isinstance(entry_item, dict):
            continue
        kind = entry_item.get("kind")
        if kind == _OUTBOX_TEXT and isinstance(entry_item.get("text"), str):
            state.items.append({"kind": _OUTBOX_TEXT, "text": entry_item["text"]})
        elif kind == _OUTBOX_MEDIA and isinstance(entry_item.get("path"), str):
            rec = {"kind": _OUTBOX_MEDIA, "path": entry_item["path"]}
            cap = entry_item.get("caption")
            if isinstance(cap, str) and cap:
                rec["caption"] = cap
            state.items.append(rec)
    if not state.items:
        state.flush_header_sent = False
    return state


def _outbox_load() -> list[dict]:
    """Compatibility accessor: return the current outbox items as a list."""
    return list(_outbox_load_state().items)


def _outbox_save_state(state: OutboxState) -> bool:
    """Atomically persist *state*; on OSError keep an in-memory authority.

    Returns ``True`` on success (dirty slot popped), ``False`` on write failure
    (dirty slot installed with the failure-time disk signature).
    """
    path = config.pending_reply_path
    abs_path = os.path.abspath(path)
    data = list(state.items)
    if state.flush_header_sent and data:
        data.insert(0, {"kind": _FLUSH_SENTINEL_KIND, "header_sent": True})
    tmp_path = f"{path}.tmp.{os.getpid()}"
    try:
        parent = os.path.dirname(abs_path) or "."
        os.makedirs(parent, exist_ok=True)
        fd = os.open(
            tmp_path,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, path)
    except OSError as e:
        logger.warning("待发队列落盘失败，已保留内存队列等待重试 (items=%d): %s", len(state.items), e)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        _dirty_put(abs_path, copy.deepcopy(state), _disk_sig(path))
        return False
    _dirty_pop(abs_path)
    return True


def _outbox_save(items: list) -> bool:
    """Compatibility wrapper around :func:`_outbox_save_state`."""
    return _outbox_save_state(OutboxState(items=list(items)))


def _retry_dirty_save() -> None:
    """Retry flushing the current path's dirty slot before any early return (F7)."""
    abs_path = os.path.abspath(config.pending_reply_path)
    entry = _dirty_get(abs_path)
    if entry is None:
        return
    state, cached_sig = entry
    # S9: an external writer may have rewritten/recreated the disk file after
    # our save failed.  Never overwrite it with the stale in-memory slot; drop
    # the slot and let the next _outbox_load_state() read the real disk content.
    if cached_sig != _disk_sig(config.pending_reply_path):
        logger.warning("待发队列磁盘已被外部改写，丢弃脏槽不覆盖: %s", config.pending_reply_path)
        _dirty_pop(abs_path)
        return
    _outbox_save_state(state)


def _outbox_append_many(new_items: list[dict]) -> None:
    """Append one or more undeliverable payloads atomically under caps.

    Called with ``_outbox_lock`` already held by the public entry point; this
    helper never acquires it itself (F6).
    """
    if not new_items:
        return
    state = _outbox_load_state()
    state.items.extend(new_items)
    max_items = max(1, int(getattr(config, "pending_reply_max_items", 30) or 30))
    max_bytes = max(1024, int(getattr(config, "pending_reply_max_bytes", 1024 * 1024) or 1024 * 1024))
    dropped = 0
    if len(state.items) > max_items:
        excess = len(state.items) - max_items
        state.items = state.items[excess:]
        dropped += excess
    if len(state.items) > 1:
        item_lens = [
            len(json.dumps(entry, ensure_ascii=False).encode("utf-8"))
            for entry in state.items
        ]
        # Exact UTF-8 size of json.dumps(items, ensure_ascii=False): "[" + ", ".join(...) + "]"
        total_bytes = 2 + sum(item_lens) + 2 * (len(item_lens) - 1)
        if total_bytes > max_bytes:
            drop_count = 0
            limit_idx = len(item_lens) - 1
            while drop_count < limit_idx and total_bytes > max_bytes:
                total_bytes -= item_lens[drop_count] + 2
                drop_count += 1
            if drop_count:
                state.items = state.items[drop_count:]
                dropped += drop_count
            while len(state.items) > 1 and len(json.dumps(state.items, ensure_ascii=False).encode("utf-8")) > max_bytes:
                state.items = state.items[1:]
                dropped += 1
    if dropped:
        logger.warning("待发队列超限，丢弃最旧的 %d 条", dropped)
    _outbox_save_state(state)


def _outbox_append(item: dict) -> None:
    """Append one undeliverable payload, applying the count/size caps."""
    _outbox_append_many([item])


async def _deliver_now(client: ILinkClient, item: dict, context_token: str):
    """Attempt one outbox payload with *context_token*; return a SendResult."""
    if item.get("kind") == _OUTBOX_MEDIA:
        return await send_media_to_user(
            client,
            item["path"],
            caption=item.get("caption", ""),
            context_token=context_token,
            queue_on_failure=False,
        )
    return await send_to_user(
        client, item.get("text", ""), context_token=context_token, queue_on_failure=False,
    )


# Resolved at call time so ``mock.patch.object(main, ...)`` keeps working
# after the extraction.  The import-time objects are captured below.
_ORIG_DELIVER_NOW = _deliver_now
_ORIG_SEND_TO_USER = None   # assigned after send_to_user is defined
_ORIG_SEND_TEXT_CHUNKS = None


def _resolve_facade(name: str, orig):
    return resolve_facade_attr("wechatbridge.main", name, orig, orig)


# Sentinel: the awaited task itself was cancelled (its send died instead of
# producing a real outcome). Returned by ``_wait_real_outcome``.
_SEND_DIED = object()


def _uncancel_current_task() -> None:
    """Balance one absorbed cancellation on the CURRENT task.

    ``Task.uncancel()`` exists on Python 3.11+; older interpreters simply
    skip it (the pending-cancel count only matters for TaskGroup-style
    propagation, so absorption stays correct without it).
    """
    task = asyncio.current_task()
    if task is not None and hasattr(task, "uncancel"):
        task.uncancel()


async def _wait_real_outcome(task):
    """Await *task*'s REAL outcome, immune to re-cancellation of THIS task.

    A second /stop (or a relogin drain) cancel arriving while the real outcome
    is still awaited must not abort the in-flight send: every re-cancellation
    of the current task is absorbed (balanced with ``uncancel()``) and the
    shielded *task* runs to its true result. Returns that result, or
    ``_SEND_DIED`` when *task* itself was cancelled. Other exceptions
    propagate unchanged.
    """
    while True:
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.cancelled():
                return _SEND_DIED
            _uncancel_current_task()


async def flush_pending_replies(client: ILinkClient, context_token: str = "") -> None:
    """Try to deliver everything in the outbox with *context_token* (or the
    newest tracked one).  Delivered entries leave the queue; the rest stay.

    Called right after an inbound message passes access control and before its
    body is handled, so the user sees the backlog ahead of the new reply.

    Cancellation-safe: each delivered/skipped item is persisted immediately,
    and an in-flight send is shielded (waited out, then the cancellation is
    re-raised), so a /stop early cancel never re-sends sent items/chunks.
    """
    async with _outbox_lock:
        # F7: the empty-queue dirty retry MUST run before the early return.
        _retry_dirty_save()
        state = _outbox_load_state()
        items = state.items
        if not items:
            return
        token = context_token or get_latest_context_token()
        if not token:
            return
        remaining: list = []
        header_sent = state.flush_header_sent

        # Pre-count deliverable entries for the merge header.  Text entries
        # and readable media count; missing/unreadable media must NOT inflate
        # the "补发 N 条" count.  Recomputed fresh on every flush (S7).
        def _media_unreadable_sync(path: str) -> bool:
            if not path:
                return True
            try:
                st = os.lstat(path)
                if not stat.S_ISREG(st.st_mode):
                    return True
                open_flags = (
                    os.O_RDONLY
                    | getattr(os, "O_NONBLOCK", 0)
                    | getattr(os, "O_NOFOLLOW", 0)
                )
                fd = os.open(path, open_flags)
                try:
                    return not stat.S_ISREG(os.fstat(fd).st_mode)
                finally:
                    os.close(fd)
            except OSError:
                return True

        valid_count = 0
        media_unreadable_cache: dict[str, bool] = {}
        for it in items:
            if it.get("kind") != _OUTBOX_MEDIA:
                valid_count += 1
                continue
            mp = it.get("path", "")
            if mp not in media_unreadable_cache:
                media_unreadable_cache[mp] = await asyncio.to_thread(_media_unreadable_sync, mp)
            if not media_unreadable_cache[mp]:
                valid_count += 1
        if valid_count > 1:
            flush_header = f"> **补发 {valid_count} 条未送达回复**\n---\n\n"
        else:
            flush_header = "> **补发未送达回复**\n---\n\n"

        raw_limit = getattr(config, "message_chunk_chars", 2000)
        chunk_limit = (
            raw_limit
            if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) and raw_limit > 0
            else 2000
        )

        deliver = _resolve_facade("_deliver_now", _ORIG_DELIVER_NOW)
        send_text = _resolve_facade("send_to_user", _ORIG_SEND_TO_USER)
        # A /stop (or a relogin drain) may cancel THIS task while an item is
        # in flight. Remember the first cancellation so the queue state can
        # be persisted to the send's TRUE outcome before it propagates --
        # otherwise the next flush re-sends everything that already went out.
        cancelled_exc: BaseException | None = None

        async def _deliver_shielded(payload_item: dict):
            nonlocal cancelled_exc
            deliver_task = asyncio.ensure_future(deliver(client, payload_item, token))
            try:
                return await asyncio.shield(deliver_task)
            except asyncio.CancelledError as exc:
                if cancelled_exc is None:
                    cancelled_exc = exc
                try:
                    res = await _wait_real_outcome(deliver_task)
                    return None if res is _SEND_DIED else res
                except Exception:
                    return None

        for idx, item in enumerate(items):
            if item.get("kind") == _OUTBOX_MEDIA:
                media_path = item.get("path", "")
                unreadable = media_unreadable_cache.get(media_path)
                if unreadable is None:
                    unreadable = await asyncio.to_thread(_media_unreadable_sync, media_path)
                if unreadable:
                    logger.warning("待发队列媒体文件不存在或不可读，跳过: %s", _redact_live_key(media_path))
                    notify_task = asyncio.ensure_future(send_text(
                        client,
                        f"待发文件已失效，已跳过：{os.path.basename(media_path) or '未知文件'}",
                        context_token=token,
                        queue_on_failure=False,
                    ))
                    try:
                        outcome = await asyncio.shield(notify_task)
                    except asyncio.CancelledError as exc:
                        # Cancel-safe wait: the skip notice itself may be
                        # interrupted by /stop or a relogin drain. Remember
                        # the FIRST cancel, absorb further cancels until the
                        # notice's REAL outcome arrives, then persist (or
                        # leave for retry) and re-raise.
                        if cancelled_exc is None:
                            cancelled_exc = exc
                        outcome = await _wait_real_outcome(notify_task)
                    # Drop the item only after the user really received the
                    # skip notice. Failed/killed notices leave it for retry.
                    if outcome is _SEND_DIED or not send_succeeded(outcome):
                        if cancelled_exc is not None:
                            raise cancelled_exc
                        remaining.extend(items[idx:])
                        break
                    _outbox_save_state(
                        OutboxState(items=items[idx + 1:], flush_header_sent=header_sent)
                    )
                    if cancelled_exc is not None:
                        raise cancelled_exc
                    continue
            payload = item
            attach_header = item.get("kind") == _OUTBOX_TEXT and not header_sent

            def _split_within_limit(text: str, limit: int) -> list[str]:
                if not text:
                    return []
                out_chunks: list[str] = []
                for part in split_message_chunks(text, limit):
                    if not part:
                        continue
                    if len(part) <= limit:
                        out_chunks.append(part)
                    else:
                        for start in range(0, len(part), limit):
                            out_chunks.append(part[start:start + limit])
                return out_chunks

            async def _send_strict_header_and_body(
                h_chunks: list[str],
                b_chunks: list[str],
                *,
                finish_on_cancel: bool,
            ) -> bool:
                """Send header chunks then body chunks strictly <= chunk_limit.

                Persists exact progress after every chunk; marks header_sent=True
                immediately after the first header chunk succeeds. Returns False
                if a chunk failed (caller must break out of outer loop).
                """
                nonlocal header_sent
                body_items = [{"kind": _OUTBOX_TEXT, "text": c} for c in b_chunks]
                for hidx, h_chunk in enumerate(h_chunks):
                    h_res = await _deliver_shielded({"kind": _OUTBOX_TEXT, "text": h_chunk})
                    if not send_succeeded(h_res):
                        if hidx == 0:
                            remaining.extend(items[idx:])
                        else:
                            rem_h_items = [{"kind": _OUTBOX_TEXT, "text": c} for c in h_chunks[hidx:]]
                            remaining.extend(rem_h_items)
                            remaining.extend(body_items)
                            remaining.extend(items[idx + 1:])
                        return False
                    header_sent = True
                    rem_h_items = [{"kind": _OUTBOX_TEXT, "text": c} for c in h_chunks[hidx + 1:]]
                    _outbox_save_state(
                        OutboxState(
                            items=rem_h_items + body_items + items[idx + 1:],
                            flush_header_sent=True,
                        )
                    )
                    if cancelled_exc is not None and not finish_on_cancel:
                        raise cancelled_exc
                if not h_chunks:
                    header_sent = True
                    _outbox_save_state(
                        OutboxState(items=body_items + items[idx + 1:], flush_header_sent=True)
                    )
                for bidx, b_item in enumerate(body_items):
                    b_res = await _deliver_shielded(b_item)
                    if not send_succeeded(b_res):
                        remaining.extend(body_items[bidx:])
                        remaining.extend(items[idx + 1:])
                        return False
                    _outbox_save_state(
                        OutboxState(items=body_items[bidx + 1:] + items[idx + 1:], flush_header_sent=True)
                    )
                    if cancelled_exc is not None and not finish_on_cancel:
                        raise cancelled_exc
                return True

            if attach_header and len(flush_header) + len(item["text"]) > chunk_limit:
                if chunk_limit > len(flush_header):
                    body_budget = chunk_limit - len(flush_header)
                    body_chunks = [c for c in split_message_chunks(item["text"], body_budget) if c]
                    if body_chunks and len(flush_header) + len(body_chunks[0]) <= chunk_limit:
                        first_payload = {"kind": _OUTBOX_TEXT, "text": flush_header + body_chunks[0]}
                        first_res = await _deliver_shielded(first_payload)
                        if not send_succeeded(first_res):
                            remaining.extend(items[idx:])
                            break
                        header_sent = True
                        tail_texts: list[str] = []
                        for c in body_chunks[1:]:
                            tail_texts.extend(_split_within_limit(c, chunk_limit))
                        tail_items = [{"kind": _OUTBOX_TEXT, "text": c} for c in tail_texts]
                        _outbox_save_state(
                            OutboxState(items=tail_items + items[idx + 1:], flush_header_sent=header_sent)
                        )
                        if cancelled_exc is not None:
                            raise cancelled_exc
                        failed_sub = False
                        for sidx, sub_item in enumerate(tail_items):
                            sub_res = await _deliver_shielded(sub_item)
                            if not send_succeeded(sub_res):
                                remaining.extend(tail_items[sidx:])
                                remaining.extend(items[idx + 1:])
                                failed_sub = True
                                break
                            _outbox_save_state(
                                OutboxState(items=tail_items[sidx + 1:] + items[idx + 1:], flush_header_sent=header_sent)
                            )
                            if cancelled_exc is not None:
                                raise cancelled_exc
                        if failed_sub:
                            break
                        logger.info("待发队列已冲刷第 %d/%d 条", idx + 1, len(items))
                        continue
                    # Fenced code block or edge case caused body_chunks[0] to overflow body_budget:
                    # send header and body strictly within chunk_limit so send_to_user never re-splits.
                    h_chunks = _split_within_limit(flush_header, chunk_limit)
                    b_chunks = _split_within_limit(item["text"], chunk_limit)
                    if not await _send_strict_header_and_body(h_chunks, b_chunks, finish_on_cancel=False):
                        break
                    logger.info("待发队列已冲刷第 %d/%d 条", idx + 1, len(items))
                    continue
                # chunk_limit <= len(flush_header): send header chunks then body chunks strictly <= chunk_limit.
                # Finish remaining chunks of the current item while all succeed under cancel (preserving
                # single-item cancel-safety), while stopping immediately on any chunk failure so delivered
                # prefixes are never replayed.
                h_chunks = _split_within_limit(flush_header, chunk_limit)
                b_chunks = _split_within_limit(item["text"], chunk_limit)
                if not await _send_strict_header_and_body(h_chunks, b_chunks, finish_on_cancel=True):
                    break
                if cancelled_exc is not None:
                    raise cancelled_exc
                logger.info("待发队列已冲刷第 %d/%d 条", idx + 1, len(items))
                continue
            if item.get("kind") == _OUTBOX_TEXT and not attach_header and len(item["text"]) > chunk_limit:
                b_chunks = _split_within_limit(item["text"], chunk_limit)
                body_items = [{"kind": _OUTBOX_TEXT, "text": c} for c in b_chunks]
                failed_sub = False
                for sidx, sub_item in enumerate(body_items):
                    sub_res = await _deliver_shielded(sub_item)
                    if not send_succeeded(sub_res):
                        remaining.extend(body_items[sidx:])
                        remaining.extend(items[idx + 1:])
                        failed_sub = True
                        break
                    _outbox_save_state(
                        OutboxState(items=body_items[sidx + 1:] + items[idx + 1:], flush_header_sent=header_sent)
                    )
                    if cancelled_exc is not None:
                        raise cancelled_exc
                if failed_sub:
                    break
                logger.info("待发队列已冲刷第 %d/%d 条", idx + 1, len(items))
                continue
            if attach_header:
                payload = {"kind": _OUTBOX_TEXT, "text": flush_header + item["text"]}
            # Cancellation-safe delivery: shield the in-flight send so an
            # early cancel cannot abort it halfway (multi-chunk texts
            # included); wait for its REAL outcome -- even under multiple
            # interleaved cancels -- persist the queue, then re-raise. The
            # failure path below keeps its original semantics.
            result = await _deliver_shielded(payload)
            if send_succeeded(result):
                if attach_header:
                    header_sent = True
                logger.info("待发队列已冲刷第 %d/%d 条", idx + 1, len(items))
                # Persist immediately: a cancel during the NEXT item must not
                # re-send this one.
                _outbox_save_state(
                    OutboxState(items=items[idx + 1:], flush_header_sent=header_sent)
                )
                if cancelled_exc is not None:
                    raise cancelled_exc
            else:
                # Keep this and every later entry untouched: order must not
                # change, and the token is dead for all of them anyway.
                # If a media item's caption already landed before the media
                # itself failed, strip the delivered caption so the next flush
                # does not send it a second time.
                kept_cur = item
                if (
                    item.get("kind") == _OUTBOX_MEDIA
                    and item.get("caption")
                    and getattr(client, "_last_media_caption_sent", False) is True
                ):
                    kept_cur = {k: v for k, v in item.items() if k != "caption"}
                remaining.append(kept_cur)
                remaining.extend(items[idx + 1:])
                break

        if remaining:
            final_state = OutboxState(items=remaining, flush_header_sent=header_sent)
        else:
            final_state = OutboxState(items=[], flush_header_sent=False)
        _outbox_save_state(final_state)
        if remaining:
            logger.warning("待发队列仍有 %d 条未送达", len(remaining))
        if cancelled_exc is not None:
            raise cancelled_exc


async def _send_text_chunks(
    client: ILinkClient,
    to_user: str,
    chunks: list[str],
    token: str,
):
    """Send *chunks* sequentially; return (final_result, unsent_chunks)."""
    for idx, chunk in enumerate(chunks):
        result = await client.send_message(
            to_user_id=to_user,
            text=chunk,
            context_token=token,
            baseurl=client.state.baseurl,
            bot_token=client.state.bot_token,
        )
        if not send_succeeded(result):
            return result, chunks[idx:]
    return SendResult.OK, []


_ORIG_SEND_TEXT_CHUNKS = _send_text_chunks


async def send_to_user(
    client: ILinkClient,
    text: str,
    *,
    context_token: str = "",
    to_user: str = "",
    queue_on_failure: bool = True,
    use_latest_token: bool = True,
):
    """Send *text* to the (single) user, preferring the newest context_token.

    On TOKEN_INVALID, re-reads the newest token and retries ONCE with it when a
    fresher token arrived mid-flight.  Still failing → append the undelivered
    text to the persistent outbox (unless ``queue_on_failure`` is False).
    """
    token = context_token
    newest = get_latest_context_token() if use_latest_token else ""
    if newest:
        token = newest
    to_user = to_user or _default_reply_to(client)
    if not to_user or not token:
        logger.warning("无法回复用户（to_user=%s token=%s）", bool(to_user), bool(token))
        if text and queue_on_failure and token:
            async with _outbox_lock:
                _outbox_append({"kind": _OUTBOX_TEXT, "text": text})
        return SendResult.FAILED

    raw_limit = getattr(config, "message_chunk_chars", 2000)
    limit = raw_limit if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) else 2000
    chunks = split_message_chunks(text, limit)
    send_chunks = _resolve_facade("_send_text_chunks", _ORIG_SEND_TEXT_CHUNKS)
    result, remaining = await send_chunks(client, to_user, chunks, token)
    if send_succeeded(result):
        return result
    if result is SendResult.TOKEN_INVALID and use_latest_token:
        fresh = get_latest_context_token()
        if fresh and fresh != token:
            logger.info("context_token 已失效，用最新 token 重发一次")
            result, remaining = await send_chunks(client, to_user, remaining, fresh)
            if send_succeeded(result):
                return result
    if queue_on_failure:
        unsent_chunks = [c for c in remaining if c]
        if unsent_chunks:
            logger.warning(
                "回复发送失败（%s），已写入待发队列（%d 块）",
                getattr(result, "name", result),
                len(unsent_chunks),
            )
            async with _outbox_lock:
                _outbox_append_many(
                    [{"kind": _OUTBOX_TEXT, "text": chunk} for chunk in unsent_chunks]
                )
    return result


_ORIG_SEND_TO_USER = send_to_user


def _make_media_outbox_entry(path: str, caption: str) -> dict:
    entry = {"kind": _OUTBOX_MEDIA, "path": path}
    if caption:
        entry["caption"] = caption
    return entry


async def send_media_to_user(
    client: ILinkClient,
    path: str,
    *,
    caption: str = "",
    context_token: str = "",
    to_user: str = "",
    queue_on_failure: bool = True,
):
    """Send one media file through the same token-refresh + outbox rules."""
    pending_caption = caption if isinstance(caption, str) else ""
    token = context_token
    newest = get_latest_context_token()
    if newest:
        token = newest
    to_user = to_user or _default_reply_to(client)
    if not to_user or not token:
        logger.warning("无法发送文件（to_user=%s token=%s）", bool(to_user), bool(token))
        if queue_on_failure and path:
            async with _outbox_lock:
                _outbox_append(_make_media_outbox_entry(path, pending_caption))
        return SendResult.FAILED

    if isinstance(getattr(client, "_last_media_caption_sent", None), bool):
        client._last_media_caption_sent = False
    result = await client.send_media(
        to_user_id=to_user,
        baseurl=client.state.baseurl,
        bot_token=client.state.bot_token,
        context_token=token,
        path=path,
        caption=pending_caption,
    )
    if getattr(client, "_last_media_caption_sent", False) is True:
        pending_caption = ""
    if send_succeeded(result):
        return result
    if result is SendResult.TOKEN_INVALID:
        fresh = get_latest_context_token()
        if fresh and fresh != token:
            logger.info("context_token 已失效，用最新 token 重发文件一次")
            if isinstance(getattr(client, "_last_media_caption_sent", None), bool):
                client._last_media_caption_sent = False
            result = await client.send_media(
                to_user_id=to_user,
                baseurl=client.state.baseurl,
                bot_token=client.state.bot_token,
                context_token=fresh,
                path=path,
                caption=pending_caption,
            )
            if getattr(client, "_last_media_caption_sent", False) is True:
                pending_caption = ""
            if send_succeeded(result):
                return result
    if queue_on_failure and path:
        logger.warning("文件发送失败（%s），已写入待发队列: %s", getattr(result, "name", result), _redact_live_key(path))
        async with _outbox_lock:
            _outbox_append(_make_media_outbox_entry(path, pending_caption))
    return result


def _default_reply_to(client: ILinkClient) -> str:
    """Addressing for sends not tied to a specific inbound message."""
    return getattr(client, "_reply_to_user", "") or _get_last_inbound_user()
