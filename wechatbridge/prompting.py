"""L3 prompt-assembly pipeline with isolated context providers (seam 1).

Wired into ``main._run_llm_with_guard`` in a later commit.  Zero providers is
byte-for-byte identity (returns the *same* ``user_text`` object).  Provider
failures and a 2.0s per-provider timeout are isolated to a WARNING, each block
is sanitised at the session/add-dir paths, and the assembled prompt is capped
at an 8192-byte context budget.  Depends on ``config, result, media,
workspace, security`` and never imports ``inbound_media`` (L5).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from .config import config
from .media import MediaItem
from .result import resolve_facade_attr
from .security import _sanitize_prompt_at_paths
from .workspace import get_session_dir

logger = logging.getLogger("wechatbridge.runner.prompting")

_MAX_CONTEXT_BYTES = 8192
_PROVIDER_TIMEOUT_S = 2.0
_SEPARATOR = "\n\n"


@dataclass(frozen=True, slots=True)
class ContextBlock:
    text: str
    source: str
    budget_bytes: int = 4096
    optional: bool = True


@dataclass(frozen=True, slots=True)
class PromptContext:
    user_text: str
    media_items: tuple[MediaItem, ...] = ()
    backend: str = ""
    from_user: str = ""
    rp_mode: bool = False


ContextProvider = Callable[[PromptContext], ContextBlock | None]

_providers: list[ContextProvider] = []
# v1.19.0: per-provider timeout override. A provider without an entry keeps
# the original 2.0s; zero providers remains byte-for-byte identity.
_provider_timeouts: dict[ContextProvider, float] = {}


def register_context_provider(
    fn: ContextProvider, *, timeout_s: float | None = None
) -> None:
    if not any(p is fn for p in _providers):
        _providers.append(fn)
    if timeout_s is not None:
        _provider_timeouts[fn] = float(timeout_s)
    else:
        _provider_timeouts.pop(fn, None)


def clear_context_providers() -> None:
    _providers.clear()
    _provider_timeouts.clear()


def _truncate_utf8(text: str, budget: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= budget:
        return text
    return encoded[:budget].decode("utf-8", errors="ignore")


async def assemble_prompt(user_text: str, ctx: PromptContext | None = None) -> str:
    """Assemble context blocks before ``user_text``.

    Returns ``user_text`` itself (same object) when no providers are
    registered.  Never strips or rewrites it.  ``user_text`` is never trimmed
    to fit the budget; only optional context blocks are dropped/truncated.
    """
    from .tavern_rp import is_rp_mode_active
    if (ctx is not None and ctx.rp_mode) or is_rp_mode_active():
        return user_text
    if not _providers:
        return user_text

    if ctx is None:
        ctx = PromptContext(user_text=user_text)

    session_dir = get_session_dir()
    blocks: list[ContextBlock] = []
    for provider in list(_providers):
        timeout = _provider_timeouts.get(provider, _PROVIDER_TIMEOUT_S)
        try:
            block = await asyncio.wait_for(
                asyncio.to_thread(provider, ctx), timeout=timeout
            )
        except asyncio.TimeoutError:
            logger.warning("context provider timed out; skipping")
            continue
        except Exception as e:
            logger.warning("context provider failed; skipping: %s", e)
            continue
        if block is None:
            continue
        # Every block is sanitised at session/add-dir paths before assembly.
        block_text = _sanitize_prompt_at_paths(block.text, session_dir)
        blocks.append(
            ContextBlock(
                text=block_text,
                source=block.source,
                budget_bytes=block.budget_bytes,
                optional=block.optional,
            )
        )

    if not blocks:
        return user_text

    available = _MAX_CONTEXT_BYTES - len(user_text.encode("utf-8")) - len(_SEPARATOR.encode("utf-8"))

    def block_cost(b: ContextBlock) -> int:
        return min(len(b.text.encode("utf-8")), b.budget_bytes) + len(_SEPARATOR.encode("utf-8"))

    kept = list(blocks)
    while kept and sum(block_cost(b) for b in kept) > available:
        # Drop trailing optional blocks first; user_text is never touched.
        idx = next((i for i in range(len(kept) - 1, -1, -1) if kept[i].optional), -1)
        if idx < 0:
            break
        kept.pop(idx)

    parts = []
    used = 0
    sep_bytes = len(_SEPARATOR.encode("utf-8"))
    for b in kept:
        budget = min(b.budget_bytes, max(0, available - used - sep_bytes))
        if budget <= 0:
            break
        piece = _truncate_utf8(b.text, budget)
        parts.append(piece)
        used += len(piece.encode("utf-8")) + sep_bytes

    if not parts:
        return user_text
    return _SEPARATOR.join(parts) + _SEPARATOR + user_text


def current_record():
    """Return the current turn's record (seam 3), if inside process_message."""
    from .postrun import current_turn  # lazy to avoid import cycle
    return current_turn.get()


def turn_prompt_ctx(from_user: str) -> PromptContext:
    """Build the seam-1 PromptContext from the current turn's mutable record."""
    from .postrun import current_turn
    rec = current_turn.get()
    if rec is None:
        return PromptContext(user_text="", from_user=from_user)
    return PromptContext(
        user_text=rec.user_text,
        media_items=tuple(rec.media_items),
        backend=rec.backend,
        from_user=from_user,
        rp_mode=bool(rec.rp_turn),
    )
