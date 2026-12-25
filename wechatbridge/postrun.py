"""Post-run hooks and a bounded background job queue (L2).

Wired into ``main.process_message`` in a later refactor commit.  This module
lands as a pure building block here: turn records, hook registration and a
single-consumer bounded job queue.  It never imports ``ilink``, never receives
a client and never touches the main serial lock or ``msg_tasks``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field

from .media import MediaItem
from .result import RunResult

logger = logging.getLogger("wechatbridge.runner.postrun")


@dataclass(slots=True)
class TurnRecord:
    """Structured record of the current turn, carried via ``current_turn``."""

    user_text: str = ""
    raw_user_text: str = ""
    media_items: list[MediaItem] = field(default_factory=list)
    run_result: RunResult | None = None
    is_control_cmd: bool = False
    backend: str = ""
    send_ok: bool | None = None
    # v1.18.0 persistent-memory seams (all defaulted: existing callers stay valid).
    source_msg_ids: list[str] = field(default_factory=list)
    pre_assembly_user_text: str = ""
    epoch_boundary: bool = False
    consumed_pending_confirm: bool = False
    # Runtime-audit fix: set by main.process_message when the turn was
    # cancelled mid-flight (/stop or relogin drain). Post-run hooks that
    # persist state (memory ingest) MUST skip such turns.
    cancelled: bool = False
    rp_turn: bool = False


current_turn: ContextVar[TurnRecord | None] = ContextVar(
    "wcb_turn", default=None
)

_post_run_hooks: list[Callable[[TurnRecord], None]] = []


def register_post_run_hook(fn: Callable[[TurnRecord], None]) -> None:
    """Register a synchronous post-run hook (dedup by identity)."""
    if not any(existing is fn for existing in _post_run_hooks):
        _post_run_hooks.append(fn)


def clear_post_run_hooks() -> None:
    _post_run_hooks.clear()


async def fire_post_run(record: TurnRecord) -> None:
    """Fire all hooks, isolating per-hook failures.

    ``CancelledError`` is re-raised so relogin's ``msg_tasks`` drain can still
    cancel the serial worker.
    """
    for fn in list(_post_run_hooks):
        try:
            fn(record)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("post-run hook failed (isolated)")


# --- bounded background job queue -------------------------------------------------

_JOBS_MAX = 64
_jobs: asyncio.Queue | None = None
_worker: asyncio.Task | None = None
_closing = False
_dropped = 0


def start_background_worker(maxsize: int = _JOBS_MAX) -> None:
    """Start the process-level single consumer. Call once outside main_loop."""
    global _jobs, _worker, _closing, _dropped
    if _worker is not None and not _worker.done():
        return
    _jobs = asyncio.Queue(maxsize=max(1, int(maxsize)))
    _closing = False
    _dropped = 0
    _worker = asyncio.create_task(_background_loop(), name="wcb-background")


def submit_background(fn: Callable[[], Awaitable[None]]) -> bool:
    """Enqueue an ``async def`` job. Never blocks the message path."""
    global _dropped
    if _closing or _jobs is None:
        _dropped += 1
        logger.warning("background queue not running; job dropped (total=%d)", _dropped)
        return False
    try:
        _jobs.put_nowait(fn)
        return True
    except asyncio.QueueFull:
        _dropped += 1
        logger.warning("background queue full; job dropped (total=%d)", _dropped)
        return False


async def _background_loop() -> None:
    # Capture the queue locally: shutdown_background() may reset the global
    # _jobs to None, but this worker must keep consuming/acking the queue it
    # was started with (avoids restart-interleaving AttributeError).
    queue = _jobs
    assert queue is not None
    while True:
        job = await queue.get()
        try:
            await job()
        except asyncio.CancelledError:
            # Worker cancelled during a job (bounded shutdown): propagate so
            # shutdown_background can reap us, but still balance task_done.
            raise
        except Exception:
            logger.exception("background job failed (isolated)")
        finally:
            queue.task_done()


async def shutdown_background(timeout: float = 10.0) -> int:
    """Stop accepting jobs, drain with a bound, cancel leftovers.

    Returns the number of jobs dropped (queue-full + cancelled on shutdown).
    """
    global _closing, _worker, _jobs, _dropped
    _closing = True
    if _jobs is None:
        return _dropped
    worker = _worker
    queue = _jobs
    try:
        await asyncio.wait_for(queue.join(), timeout)
        return _dropped
    except (asyncio.TimeoutError, TimeoutError):
        remaining = queue.qsize()
        _dropped += remaining
        logger.warning(
            "background shutdown timed out; cancelling worker, dropped=%d", remaining
        )
        return _dropped
    finally:
        # Cancel and reap the worker on EVERY path (normal drain or timeout):
        # it is blocked on queue.get() with no sentinel, so join() completing
        # never wakes it.  Leaving it pending leaks a task at loop close and
        # makes a later start_background_worker() a no-op with _closing still
        # True (all subsequent jobs silently dropped).
        if worker is not None and not worker.done():
            worker.cancel()
        if worker is not None:
            try:
                await worker
            except asyncio.CancelledError:
                pass
        _worker = None
        _jobs = None
