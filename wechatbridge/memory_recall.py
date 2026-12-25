"""L3.5 synchronous persistent-memory recall provider (v1.18.1).

Depends on ``config, media, memory_store, prompting, workspace`` only. Runs
inside a worker thread under ``prompting.assemble_prompt`` (2.0s outer timeout)
and enforces its own 1.5s monotonic hard deadline.

v1.18.1 corrections:

* Exclusion is a *recent window* inside the current epoch (last K turns OR M
  minutes) instead of the whole current epoch. Older same-epoch history and
  every prior-epoch turn are fully recallable even when ``epoch == 1``.
* Query terms are OVERLAPPING trigrams (step 1) from meta-dialogue-stripped
  segments; admission is query-character-position union coverage
  (``covered_chars >= 4`` and ``coverage_ratio >= 0.34``), never hit counts and
  never BM25. Text < 3 effective chars is skipped entirely.
* Time decay is *only* a bounded ordering multiplier (``0.7 + 0.3 * decay``);
  it never blocks admission.
* ``/recall last`` records the top-5 candidates including every rejected one
  with full calibration fields (no user content). INFO logs contain only
  integer counters.
"""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import re
import sqlite3
import stat
import sys
import threading
import time

from . import memory_embed as embed
from . import memory_store as store
from . import memory_vector as vector
from . import security
from .config import config
from .media import MediaItem
from .prompting import ContextBlock, PromptContext
from .workspace import get_session_dir

logger = logging.getLogger("wechatbridge.memory.recall")

_DEADLINE_S = 1.5
_MAX_QUERY_TERMS = 24
_MAX_CANDIDATES = 32
_MIN_COVERED_CHARS = 4
_MIN_COVERAGE_RATIO = 0.34
_MAX_SNIPPET_USER_BYTES = 180
_MAX_SNIPPET_REPLY_BYTES = 320

_PUNCT_RE = re.compile(r"[^\w\u4e00-\u9fff]+", re.UNICODE)
_CHUNK_RE = re.compile(r"[\u4e00-\u9fff]+|[A-Za-z0-9]+")
_ASCII_RE = re.compile(r"[A-Za-z0-9]+")
_AT_NOISE_RE = re.compile(r"@[^\s]+")
_URL_NOISE_RE = re.compile(r"https?://\S+")
_REF_BLOCK_RE = re.compile(r"^\[引用消息\].*?(?=\n\n|\Z)", re.S | re.M)

# Pure meta-dialogue prefixes/hedges. Replaced by a SPACE (never deleted
# outright) so two CJK runs cannot glue into a bogus cross-boundary trigram.
_STOP_PHRASES = (
    "帮我看看这个", "帮我看一下", "帮我看看", "帮我",
    "我上次问的", "我上次说的", "上次问的", "上次说的",
    "之前问的", "之前说的", "之前聊过的", "之前聊的",
    "刚才问的", "刚才说的", "上周说的", "前几天说的",
    "你还记得吗", "还记得吗", "能想起来吗",
    "请问一下", "请问",
)
# Whole-segment stop words (only filter a segment when it EQUALS one of these).
_STOP_SEGS = frozenset({
    "请问", "帮我", "那个", "这个", "一下", "谢谢", "麻烦", "怎么", "什么",
    "为什么", "放哪了", "在哪", "是什么", "好吗", "可以吗", "请", "帮我看看",
    "问题", "上次", "之前", "刚才", "记得", "记得吗",
})
# Functional 3-grams (question tails / generic "出问题" filler) — filtered at
# the trigram level so "A怎么样" and "B怎么样" never cross-match, while a
# same-topic "天气怎么样" still yields "天气怎"/"气怎么" real hits.
_STOP_TRIGRAMS = frozenset({
    "请问一", "问一下", "帮我看", "我看看", "看看这", "看这个", "看下这",
    "是什么", "为什么", "怎么回", "怎么弄", "怎么办", "怎么样", "怎么写",
    "怎么用", "怎么配", "怎么改", "怎么查", "怎么看",
    "什么时", "么时候", "叫什么", "是哪个", "在哪里", "放哪了",
    "我上次", "上次问", "次问的", "问的是", "上次说", "之前说", "之前问",
    "有没有", "好不好", "可以吗", "能不能", "行不行", "对不对",
    "你还记", "还记得", "记得吗", "想起来",
    "谢谢你", "谢谢谢", "麻烦你", "那个时",
    "又出问", "出问题", "问题了", "有问题", "没问题", "个问题", "的问题",
})
_LOW_INFO_CHARS = frozenset("的了是在有和与及把被让给向从到对为着过吗呢吧啊呀哦哈这那你我他她它个们")

_last_recall: dict = {}

# Monotonic per-process recall generation. Every provider invocation bumps it;
# a late-arriving staged write checks its captured generation before touching
# ``recall/`` so it can never overwrite the next turn's files (oracle O-6).
_recall_generation = 0
_recall_generation_lock = threading.Lock()


def _next_recall_generation() -> int:
    global _recall_generation
    with _recall_generation_lock:
        _recall_generation += 1
        return _recall_generation


def _effective_backend(ctx: PromptContext) -> str:
    """Resolve the live backend even though ``ctx.backend`` is empty online.

    ``assemble_prompt`` runs BEFORE ``main`` writes ``rec.backend``, so the
    runtime context has an empty backend; fall back to the main module's
    ``_get_backend()`` (prefs) and finally config. Never imports a backend.
    """
    backend = getattr(ctx, "backend", "") or ""
    if backend:
        return backend
    try:
        main_mod = sys.modules.get("wechatbridge.main")
        if main_mod is not None and hasattr(main_mod, "_get_backend"):
            backend = str(main_mod._get_backend() or "")
    except Exception:
        backend = ""
    if backend:
        return backend
    try:
        from . import prefs
        backend = str(prefs.load_prefs().get("backend") or "")
    except Exception:
        backend = ""
    return backend or str(getattr(config, "backend", "agy") or "agy")


def _now() -> float:
    """Injectable wall clock (test seam for recent-window / ingest timing)."""
    return time.time()


# ---------------------------------------------------------------------------
# Deadline helper
# ---------------------------------------------------------------------------
class _Deadline:
    def __init__(self, seconds: float | None = None):
        self.end = time.monotonic() + (_DEADLINE_S if seconds is None else seconds)

    def expired(self) -> bool:
        return time.monotonic() >= self.end


# ---------------------------------------------------------------------------
# Text cleaning + overlapping term construction (v1.18.1)
# ---------------------------------------------------------------------------
def _strip_noise(text: str) -> str:
    """Strip @paths, URLs and composed prompt scaffolding from user text."""
    if not text:
        return ""
    s = _AT_NOISE_RE.sub(" ", text)
    s = _URL_NOISE_RE.sub(" ", s)
    s = _REF_BLOCK_RE.sub(" ", s)
    for scaffold in ("请描述这张图片的内容", "请分析这个文件", "请描述图片", "请分析文件"):
        s = s.replace(scaffold, " ")
    return s.strip()


def _build_segments(text: str) -> list[str]:
    """Split cleaned text into effective word segments (CJK runs / ASCII words).

    Meta-dialogue phrases are replaced by a space before splitting; this keeps
    the historical signature (and the exception-isolation seam) unchanged.
    """
    for phrase in _STOP_PHRASES:
        if phrase in text:
            text = text.replace(phrase, " ")
    out: list[str] = []
    for piece in _PUNCT_RE.split(text):
        if not piece:
            continue
        for chunk in _CHUNK_RE.findall(piece):
            if chunk in _STOP_SEGS:
                continue
            out.append(chunk)
    return out


def _analyze_query(text: str) -> tuple[int, list[str], list[tuple[str, tuple[int, ...]]]]:
    """Return ``(effective_chars, fts_terms, span_terms)``.

    Each unique term binds ONLY the character positions of its first query
    occurrence, so a repeated word can never inflate character coverage.
    ``span_terms`` preserves query order and is capped at ``_MAX_QUERY_TERMS``
    with information-tier priority (ASCII proper words > content trigrams >
    transition trigrams > rest) and uniform sampling within a tier.
    """
    segs = _build_segments(_strip_noise(text))
    total_effective = sum(len(s) for s in segs)
    if total_effective < 3:
        return total_effective, [], []

    candidates: list[tuple[int, str, tuple[int, ...], int]] = []
    seen: set[str] = set()
    order = 0
    base = 0
    for seg in segs:
        if _ASCII_RE.fullmatch(seg):
            if len(seg) >= 3:
                term = seg.lower()
                if term not in seen:
                    seen.add(term)
                    candidates.append((order, term, tuple(range(base, base + len(seg))), 4))
                    order += 1
        elif len(seg) >= 3:
            for i in range(len(seg) - 2):  # step 1: overlapping trigrams
                tri = seg[i:i + 3]
                if tri in _STOP_TRIGRAMS or tri in seen:
                    continue
                seen.add(tri)
                nonlow = sum(1 for ch in tri if ch not in _LOW_INFO_CHARS)
                tier = 3 if nonlow == 3 else (2 if nonlow == 2 else 1)
                candidates.append(
                    (order, tri, (base + i, base + i + 1, base + i + 2), tier)
                )
                order += 1
        base += len(seg)

    if len(candidates) > _MAX_QUERY_TERMS:
        selected: list[tuple[int, str, tuple[int, ...], int]] = []
        remaining = _MAX_QUERY_TERMS
        for tier in (4, 3, 2, 1):
            if remaining <= 0:  # earlier tiers already filled the 24-term cap
                break
            bucket = [c for c in candidates if c[3] == tier]
            if not bucket:
                continue
            if len(bucket) <= remaining:
                selected.extend(bucket)
                remaining -= len(bucket)
            else:
                step = len(bucket) / remaining
                used: set[int] = set()
                for k in range(remaining):
                    c = bucket[min(len(bucket) - 1, int(k * step))]
                    if c[0] not in used:
                        used.add(c[0])
                        selected.append(c)
                remaining = 0
                break
        selected.sort(key=lambda c: c[0])
        candidates = selected

    fts_terms = [c[1] for c in candidates]
    span_terms = [(c[1], c[2]) for c in candidates]
    return total_effective, fts_terms, span_terms


def build_query_terms(text: str) -> list[str]:
    """Build de-duplicated overlapping query terms (backward-compatible API)."""
    return _analyze_query(text)[1]


def _count_independent_hits(terms: list[str], text: str) -> int:
    """Count how many distinct query terms occur in *text* (diagnostic only)."""
    if not text:
        return 0
    low = text.lower()
    return sum(1 for t in terms if t in low)


def _compute_char_coverage(span_terms: list[tuple[str, tuple[int, ...]]],
                           combined: str) -> int:
    """Count distinct query character positions covered by any matched term."""
    if not combined or not span_terms:
        return 0
    low = combined.lower()
    covered: set[int] = set()
    for term, positions in span_terms:
        if term in low:
            covered.update(positions)
    return len(covered)


def _truncate_utf8(text: str, budget: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= budget:
        return text
    return encoded[:budget].decode("utf-8", errors="ignore")


def _decay(ts: float, half_life_days: float, now: float) -> float:
    days = max(0.0, (now - ts) / 86400.0)
    return 0.5 ** (days / max(half_life_days, 1e-6))


def _final_score(base_score: float, ts: float, half_life_days: float,
                 now: float) -> float:
    """Bounded ordering multiplier: 1.0 (now) .. 0.7 (infinitely old)."""
    return base_score * (0.7 + 0.3 * _decay(ts, half_life_days, now))


# ---------------------------------------------------------------------------
# Three-way RRF fusion (v1.19.0; only when embed_provider != 'none')
# ---------------------------------------------------------------------------
_RRF_K = 60


def _annotate_source(cands: list[dict], source: str,
                     quality_fn) -> None:
    """Record each candidate's 1-based rank + raw quality within ONE source.

    Ranks are by source quality descending. ``quality_fn(c)`` returns the
    cross-source-comparable quality in [0, 1] (base score / cosine).
    """
    if not cands:
        return
    ordered = sorted(cands, key=lambda c: float(quality_fn(c)), reverse=True)
    max_q = max((float(quality_fn(c)) for c in ordered), default=0.0)
    denom = max_q if max_q > 1e-9 else 1.0
    for idx, c in enumerate(ordered, start=1):
        per = c.setdefault("_rrf", {})
        # Normalise quality WITHIN this modality so text/dHash/cosine scores
        # are comparable; keep rank for the standard RRF reciprocal term.
        per[source] = (idx, min(1.0, max(0.0, float(quality_fn(c)) / denom)))


def _apply_rrf(cands: dict, now: float, half_life: float) -> None:
    """Fuse keyword/dHash/vector sources into ``final_score`` via RRF.

    ``rrf(c) = sum(1 / (K + rank_s(c)))``. It is combined with the best
    modality-normalised quality (``max_q``) and ONE time-decay factor;
    candidate base scores are NOT decayed again here (no double decay).
    Only admitted candidates are re-scored; admission itself is untouched.
    """
    for c in cands.values():
        per = c.get("_rrf") or {}
        if not per or not c["admitted"]:
            continue
        rrf = sum(1.0 / (_RRF_K + rank) for rank, _q in per.values())
        max_q = max((q for _rank, q in per.values()), default=0.0)
        decay_once = 0.7 + 0.3 * _decay(c["ts"], half_life, now)
        fused = min(1.0, rrf * _RRF_K * max_q * decay_once)
        c["final_score"] = fused
        c["score"] = fused


# ---------------------------------------------------------------------------
# Recent-window exclusion (current epoch only)
# ---------------------------------------------------------------------------
def _build_window(conn: sqlite3.Connection, epoch: int, excl_turns: int,
                  excl_minutes: int, now: float) -> dict:
    """Build scalar-parameter SQL predicates for qualified / excluded pools.

    The current-epoch recent window is ``within the last K turns OR within M
    minutes``. Both bounds are pushed into SQL as pure scalars (no
    ``NOT IN (?, ...)`` expansion): ``recent_rows`` is the ``ts DESC, id DESC
    LIMIT K`` prefix, so its last row is the K-th newest turn and gives an
    exact ``(ts, id)`` tuple bound. This keeps the LIMIT 32 candidate pool from
    being starved by recent in-window hits (oracle M1 / reviewer #2).
    """
    cutoff = now - excl_minutes * 60.0
    recent_rows: list[tuple] = []
    if excl_turns > 0:
        recent_rows = conn.execute(
            "SELECT id, ts FROM turns WHERE epoch >= ? "
            "ORDER BY ts DESC, id DESC LIMIT ?",
            (epoch, excl_turns),
        ).fetchall()
    recent_ids = {int(r[0]) for r in recent_rows}

    has_k = excl_turns > 0
    has_m = excl_minutes > 0
    if not has_k and not has_m:
        # No exclusion window: every history is qualified; no diagnostic pool.
        qualified, qargs = "", []
        excluded, eargs = "", []
    elif has_k and len(recent_rows) < excl_turns:
        # Fewer than K current-epoch turns exist: the whole current epoch is
        # inside the window, only prior epochs can qualify.
        qualified, qargs = "(t.epoch < ?)", [epoch]
        excluded, eargs = "(t.epoch >= ?)", [epoch]
    else:
        # Current-epoch qualified condition = older than BOTH active bounds.
        # has_k here means the K-th newest turn exists (recent_rows[-1]);
        # has_m means a minute cutoff exists.
        if has_m and has_k:
            k_id, k_ts = int(recent_rows[-1][0]), float(recent_rows[-1][1])
            if cutoff <= k_ts:
                # Minute bound is at least as old as the K bound.
                cur_q, cur_qa = "t.ts < ?", [cutoff]
            else:
                cur_q, cur_qa = (
                    "(t.ts < ? OR (t.ts = ? AND t.id < ?))",
                    [k_ts, k_ts, k_id],
                )
        elif has_m:
            cur_q, cur_qa = "t.ts < ?", [cutoff]
        else:  # has_k only
            k_id, k_ts = int(recent_rows[-1][0]), float(recent_rows[-1][1])
            cur_q, cur_qa = (
                "(t.ts < ? OR (t.ts = ? AND t.id < ?))",
                [k_ts, k_ts, k_id],
            )
        qualified = "(t.epoch < ? OR " + cur_q + ")"
        qargs = [epoch] + cur_qa
        excluded = "(t.epoch >= ? AND NOT (" + cur_q + "))"
        eargs = [epoch] + cur_qa

    def _is_excluded_recent(tid: int, ts: float, ep: int) -> bool:
        if ep < epoch:
            return False
        if has_k and tid in recent_ids:
            return True
        if has_m and ts >= cutoff:  # inclusive, mirrors SQL ts < cutoff
            return True
        return False

    return {
        "epoch": epoch,
        "qualified": qualified,
        "qargs": qargs,
        "excluded": excluded,
        "eargs": eargs,
        "is_excluded": _is_excluded_recent,
        "recent_ids": recent_ids,
    }


def _new_candidate(tid: int, ts: float, ep: int, user_text: str,
                   reply_text: str, reason: str, base_score: float,
                   now: float, half_life: float, admitted: bool,
                   reject_reason: str, covered_chars: int = 0,
                   coverage_ratio: float = 0.0, rank: float = 0.0,
                   rel_path: str = "") -> dict:
    final = _final_score(base_score, ts, half_life, now)
    return {
        "id": tid, "ts": ts, "epoch": ep,
        "user_text": user_text, "reply_text": reply_text,
        "reason": reason, "diag_reason": reason,
        "covered_chars": int(covered_chars), "coverage_ratio": float(coverage_ratio),
        "base_score": base_score, "score": final, "final_score": final,
        "rank": rank, "rel_path": rel_path,
        "admitted": bool(admitted), "reject_reason": reject_reason,
    }


# ---------------------------------------------------------------------------
# Candidate collection
# ---------------------------------------------------------------------------
def _text_candidates(conn: sqlite3.Connection, terms: list[str],
                     span_terms: list[tuple[str, tuple[int, ...]]],
                     total_effective: int, win: dict, dl: _Deadline,
                     now: float, half_life: float,
                     min_coverage: float) -> list[dict]:
    """Return text candidates from qualified + recent-excluded diagnostic pools."""
    if not terms or dl.expired():
        return []
    out: list[dict] = []
    fts_ok = store.fts_trigram_available()

    def _fetch(pool_where: str, pool_args: list, limit: int,
               fts_order: str, like_order: str) -> list[tuple]:
        nonlocal fts_ok
        if fts_ok:
            try:
                expr = " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)
                where = "turns_fts MATCH ?"
                args: list = [expr]
                if pool_where:
                    where += " AND " + pool_where
                    args += list(pool_args)
                args.append(limit)
                return conn.execute(
                    "SELECT t.id, t.ts, t.epoch, t.user_text, t.reply_text, "
                    "bm25(turns_fts, 2.0, 1.0) AS raw FROM turns_fts "
                    "JOIN turns t ON turns_fts.rowid = t.id WHERE " + where +
                    " ORDER BY " + fts_order + " LIMIT ?",
                    args,
                ).fetchall()
            except sqlite3.Error:
                fts_ok = False
        like_parts: list[str] = []
        like_args: list = []
        for t in terms:
            escaped = t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like_parts.append(
                "(t.user_text LIKE ? ESCAPE '\\' OR t.reply_text LIKE ? ESCAPE '\\')"
            )
            like_args.extend([f"%{escaped}%", f"%{escaped}%"])
        where = "(" + " OR ".join(like_parts) + ")"
        args = list(like_args)
        if pool_where:
            where += " AND " + pool_where
            args += list(pool_args)
        args.append(limit)
        try:
            return conn.execute(
                "SELECT t.id, t.ts, t.epoch, t.user_text, t.reply_text, 0.0 "
                "FROM turns t WHERE " + where + " ORDER BY t.ts DESC LIMIT ?",
                args,
            ).fetchall()
        except sqlite3.Error:
            return []

    pools = (
        (win["qualified"], win["qargs"], _MAX_CANDIDATES,
         "raw ASC, t.ts DESC", "ts DESC", False),
    )
    excluded_where = win["excluded"]
    if excluded_where:
        pools += (
            (excluded_where, win["eargs"], 5,
             "raw ASC, t.ts DESC", "ts DESC", True),
        )

    raw_scores: list[float] = []
    for pool_where, pool_args, limit, fts_order, like_order, is_diag in pools:
        if dl.expired():
            break
        rows = _fetch(pool_where, pool_args, limit, fts_order, like_order)
        raw_scores.extend(abs(float(r[5])) for r in rows)
        b_max = max(raw_scores) if raw_scores else 0.0
        for r in rows:
            tid, ts, ep, user_text, reply_text, raw = r
            # The SQL pools push only the time bound; enforce the K-turn bound
            # here. A turn excluded by K alone (old in time, but one of the
            # last K current-epoch turns) is demoted into the diagnostic pool
            # instead of being dropped, so /recall last can explain it.
            excluded_recent = win["is_excluded"](tid, ts, ep)
            # Per-row flag only: never overwrite the pool-level is_diag, or a
            # single recent hit would poison every later qualified old row.
            row_is_diag = is_diag or excluded_recent
            combined = f"{user_text}\n{reply_text}".lower()
            covered = _compute_char_coverage(span_terms, combined)
            ratio = covered / total_effective if total_effective > 0 else 0.0
            rank = (abs(float(raw)) / b_max) if b_max > 0 else 0.0
            char_bonus = min(1.0, covered / 8.0)
            base = min(1.0, 0.55 * ratio + 0.35 * char_bonus + 0.10 * rank)
            if row_is_diag:
                admitted, reject = False, "excluded_recent"
            else:
                admitted = covered >= _MIN_COVERED_CHARS and ratio >= min_coverage
                reject = "" if admitted else "below_coverage"
            out.append(_new_candidate(
                tid, ts, ep, user_text, reply_text, "关键词相关", base,
                now, half_life, admitted, reject, covered, ratio, rank,
            ))
    return out


def _image_candidates(ctx: PromptContext, conn: sqlite3.Connection, win: dict,
                      dl: _Deadline, now: float, half_life: float) -> list[dict]:
    """Find historical images via exact sha / dHash with recent-window gating."""
    out: list[dict] = []
    hamming_cap = int(getattr(config, "recall_image_hamming", 6))
    # Bound the all-media scan: ORDER BY t.ts DESC + LIMIT keeps the newest
    # 2000 linked rows, so low-dHash matches cannot be starved by an unbounded
    # join on very large libraries (oracle S3). An EXACT sha256 lookup is a
    # separate primary-key probe and must never be subject to that scan limit:
    # otherwise a re-sent old image (>2000 newer linked rows) is silently
    # dropped from recall (reviewer N1). Merge both result sets below.
    img_limit = 2000
    for item in ctx.media_items:
        if dl.expired():
            break
        if getattr(item, "kind", "") != "image":
            continue
        sha = getattr(item, "sha256", "") or ""
        inbound_hash = (
            store.compute_image_dhash(item.local_path)
            if getattr(item, "local_path", "") else ""
        )
        if not sha and not inbound_hash:
            continue
        select_sql = (
            "SELECT m.sha256, m.dhash, m.rel_path, t.id, t.ts, t.epoch, "
            "t.user_text, t.reply_text "
            "FROM media m JOIN turn_media tm ON tm.sha256 = m.sha256 "
            "JOIN turns t ON t.id = tm.turn_id "
        )
        rows: list[tuple] = []
        seen: set[tuple] = set()
        if sha:
            # Exact primary-key hit, independent of img_limit — never
            # starved by newer rows even in very large libraries.
            exact = conn.execute(
                select_sql +
                "WHERE m.sha256 = ? ORDER BY t.ts DESC LIMIT 32",
                (sha,),
            ).fetchall()
            for row in exact:
                rows.append(row)
                seen.add((int(row[3]), row[0]))
        # Approximate dHash scan, bounded and excluding rows already returned
        # by the exact probe (dedup on (turn_id, sha256)).
        if sha:
            approx_where = "WHERE m.dhash != '' AND m.sha256 != ? "
            approx_args: list = [sha, img_limit]
        else:
            approx_where = "WHERE m.dhash != '' "
            approx_args = [img_limit]
        approx = conn.execute(
            select_sql + approx_where + "ORDER BY t.ts DESC LIMIT ?",
            approx_args,
        ).fetchall()
        for row in approx:
            key = (int(row[3]), row[0])
            if key not in seen:
                rows.append(row)
                seen.add(key)
        for msha, dhash, rel_path, tid, ts, tep, user_text, reply_text in rows:
            if dl.expired():
                break
            dist = 0 if (sha and sha == msha) else (
                store.hamming_hex(inbound_hash, dhash) if inbound_hash and dhash else 65
            )
            if dist > max(16, hamming_cap):
                continue
            if dist <= hamming_cap:
                excluded = win["is_excluded"](tid, ts, tep)
                admitted, reject = (False, "excluded_recent") if excluded else (True, "")
            else:
                admitted, reject = False, "below_threshold"
            img_base = max(0.0, 1.0 - dist / 64.0)
            out.append(_new_candidate(
                tid, ts, tep, user_text, reply_text, "同一张图片", img_base,
                now, half_life, admitted, reject, rel_path=rel_path,
            ))
    return out


# ---------------------------------------------------------------------------
# Vector recall (v1.19.0, only when embed_provider != "none")
# ---------------------------------------------------------------------------
def _modality_thresholds(modality: str) -> tuple[float, float]:
    """Return ``(low, high)`` for a query/target modality pair."""
    if modality == "image_image":
        return (
            float(getattr(config, "recall_vec_image_low", 0.62)),
            float(getattr(config, "recall_vec_image_high", 0.78)),
        )
    if modality == "cross":
        return (
            float(getattr(config, "recall_vec_cross_low", 0.33)),
            float(getattr(config, "recall_vec_cross_high", 0.40)),
        )
    return (
        float(getattr(config, "recall_vec_text_low", 0.58)),
        float(getattr(config, "recall_vec_text_high", 0.75)),
    )


def _qa_turn(conn, tid: int) -> tuple | None:
    return conn.execute(
        "SELECT id, ts, epoch, user_text, reply_text FROM turns WHERE id = ?",
        (int(tid),),
    ).fetchone()


def _vector_hits(
    conn, q_vec: list[float], owner_type: str, model: str, dim: int,
    win: dict, now: float, half_life: float, modality: str,
    sub_deadline: float, fuzzy: list[dict], out: dict,
) -> None:
    """Search one embedding pool, classify by modality thresholds, merge."""
    key = (os.path.abspath(store.db_path_for_instance()), owner_type, model, dim)
    cache = getattr(_vector_state, "cache", None)
    if cache is None:
        cache = vector.VectorIndexCache()
        _vector_state.cache = cache
    if vector._get_np() is None:
        # numpy-free production path: bounded SQL scan (newest 512 rows of
        # this owner type) + pure-Python cosine. Never load the whole 20000-row
        # cache matrix and loop over it in Python (reviewer finding 3).
        c_ids, c_blobs = vector.python_candidates(
            conn, model, dim, owner_type=owner_type, limit=512,
        )
        hits = vector.python_cosine_top_k(q_vec, c_ids, c_blobs, dim, k=16)
    else:
        # numpy path keeps the matrix cache + lock-free matmul unchanged.
        hits = cache.search_top_k(key, q_vec, k=16, conn=conn)
    low, high = _modality_thresholds(modality)
    for owner_id, cosine in hits:
        if time.monotonic() >= sub_deadline:
            break
        if cosine < low:
            continue
        # Map owner -> turn id. Turn vectors carry the id directly; media
        # vectors carry the sha256, which links through turn_media.
        if owner_type == "turn":
            tids = [int(owner_id)] if str(owner_id).isdigit() else []
        else:
            tids = [
                int(r[0]) for r in conn.execute(
                    "SELECT turn_id FROM turn_media WHERE sha256 = ?", (str(owner_id),)
                ).fetchall()
            ]
        for tid in tids:
            row = _qa_turn(conn, tid)
            if row is None:
                continue
            excluded = win["is_excluded"](int(row[0]), float(row[1]), int(row[2]))
            if excluded:
                continue
            rel_path = ""
            if owner_type == "media":
                mr = conn.execute(
                    "SELECT rel_path FROM media WHERE sha256 = ?", (str(owner_id),)
                ).fetchone()
                rel_path = str(mr[0]) if mr else ""
            cand = _new_candidate(
                int(row[0]), float(row[1]), int(row[2]),
                str(row[3]), str(row[4]), "语义相关", cosine,
                now, half_life, cosine >= high, "" if cosine >= high else "fuzzy_rerank",
                rel_path=rel_path,
            )
            cand["cosine"] = round(float(cosine), 3)
            cand["modality"] = modality
            prev = out.get(tid)
            if prev is None or cosine > float(prev.get("cosine", 0.0)):
                out[tid] = cand
            if low <= cosine < high and tid in out:
                fuzzy.append(out[tid])


class _VectorState:
    cache = None


_vector_state = _VectorState()


def invalidate_vector_state() -> None:
    """Drop in-memory vector caches (called on forget/wipe/teardown)."""
    cache = getattr(_vector_state, "cache", None)
    if cache is not None:
        cache.invalidate_cache()
    _vector_state.cache = None


def _vector_candidates(
    ctx: PromptContext, conn, win: dict, dl: _Deadline,
    now: float, half_life: float,
) -> tuple[dict, list[dict]]:
    """Return (admitted vector candidates, fuzzy candidates for rerank).

    Uses an INDEPENDENT sub-deadline so a vector timeout never marks ``dl``
    expired (oracle O-4). Keyword/dHash results already locked in are safe.
    """
    out: dict[int, dict] = {}
    fuzzy: list[dict] = []
    provider = getattr(config, "embed_provider", "none")
    if provider == "none":
        return out, fuzzy
    # Cost guard: a spent daily budget degrades silently to keyword recall.
    try:
        if not embed.can_spend_tokens(conn):
            return out, fuzzy
    except Exception as e:
        logger.warning("token budget check failed: %s", type(e).__name__)
        return out, fuzzy
    embedder = embed.get_embedder()
    if not embedder.model_id or embedder.dim <= 0:
        return out, fuzzy
    model, dim = embedder.model_id, embedder.dim
    remaining = dl.end - time.monotonic()
    if remaining <= 0.2:
        return out, fuzzy
    # Independent sub-deadline: cap 1.6s, leave 0.2s headroom (oracle O-4/O-6).
    sub_end = time.monotonic() + min(1.6, remaining - 0.2)

    # Effective semantic gate: pure chit-chat (<3 effective chars) makes no
    # vector request (saves API cost, kills greeting false positives).
    total_effective, _terms, _spans = _analyze_query(ctx.user_text)
    text_vec = None
    if total_effective >= 3:
        try:
            timeout = max(0.05, min(5.0, sub_end - time.monotonic()))
            text_vec = (embedder.embed_text([ctx.user_text], timeout_s=timeout) or [None])[0]
        except Exception as e:
            logger.warning("text embedding failed: %s", type(e).__name__)
    image_vec = None
    if embedder.supports_image:
        for item in ctx.media_items:
            if getattr(item, "kind", "") != "image":
                continue
            path = getattr(item, "local_path", "")
            if not path or security.is_sensitive_artifact_path(path, ""):
                continue
            try:
                timeout = max(0.05, min(5.0, sub_end - time.monotonic()))
                image_vec = embedder.embed_image(path, getattr(item, "mime", ""), timeout_s=timeout)
            except Exception as e:
                logger.warning("image embedding failed: %s", type(e).__name__)
            break
    if text_vec is None and image_vec is None:
        return out, fuzzy

    if text_vec is not None:
        _vector_hits(conn, text_vec, "turn", model, dim, win, now, half_life,
                     "text_text", sub_end, fuzzy, out)
        _vector_hits(conn, text_vec, "media", model, dim, win, now, half_life,
                     "cross", sub_end, fuzzy, out)
    if image_vec is not None:
        _vector_hits(conn, image_vec, "media", model, dim, win, now, half_life,
                     "image_image", sub_end, fuzzy, out)
        _vector_hits(conn, image_vec, "turn", model, dim, win, now, half_life,
                     "cross", sub_end, fuzzy, out)
    # Deduplicate the fuzzy list against itself (a turn may hit both pools).
    seen_fuzzy: set[int] = set()
    fuzzy = [c for c in fuzzy if not (c["id"] in seen_fuzzy or seen_fuzzy.add(c["id"]))]
    return out, fuzzy


def _rerank_fuzzy(
    ctx: PromptContext, fuzzy: list[dict], dl: _Deadline,
) -> dict[str, bool]:
    """One batched Flash-Lite verdict; any failure conservatively rejects."""
    reranker = embed.get_reranker()
    if reranker is None or not fuzzy:
        return {}
    remaining = dl.end - time.monotonic()
    if remaining <= 0.15:
        return {}
    timeout = max(0.05, min(5.0, remaining - 0.15, 1.2))
    candidates = [
        {
            "id": str(c["id"]),
            "user_snippet": c.get("user_text", ""),
            "reply_snippet": c.get("reply_text", ""),
            "has_image": bool(c.get("rel_path")),
        }
        for c in sorted(fuzzy, key=lambda c: c.get("cosine", 0.0), reverse=True)
    ]
    return reranker.rerank_batch(ctx.user_text, candidates, timeout_s=timeout)


# ---------------------------------------------------------------------------
# Recall media staging (session-local recall/, dir_fd + O_NOFOLLOW, O-12)
# ---------------------------------------------------------------------------
def _stage_recalled_media(cands: list[dict], generation: int, ctx: PromptContext) -> None:
    """Copy admitted archived media into ``<session_dir>/recall/`` atomically.

    Opens the target dir with ``O_DIRECTORY | O_NOFOLLOW`` and uses ``dir_fd``
    for the temp file and ``os.replace`` so a concurrent symlink swap cannot
    redirect a copy outside the session (oracle O-12). A symlink directory
    abandons ALL media for this turn (text only). ``utime`` failure drops the
    single file (oracle O-5). Late generations never write (oracle O-6).
    """
    if not cands:
        return
    try:
        session_dir = get_session_dir()
    except Exception:
        return
    if not session_dir:
        return
    recall_dir = os.path.join(session_dir, "recall")
    try:
        lst = os.lstat(recall_dir)
        if stat.S_ISLNK(lst.st_mode):
            logger.warning("recall dir is a symlink; skipping media staging")
            return
        if not stat.S_ISDIR(lst.st_mode):
            os.mkdir(recall_dir, 0o700)
    except FileNotFoundError:
        try:
            os.mkdir(recall_dir, 0o700)
        except OSError:
            return
    except OSError:
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        dir_fd = os.open(recall_dir, flags)
    except OSError:
        # A symlink that appeared between lstat and open -> text only.
        logger.warning("recall dir open refused; skipping media staging")
        return
    # Per-round overwrite: clear PRIOR rounds' regular files in recall/ before
    # staging this round, but only when our generation is still current (a
    # late write from a superseded round must never clean up a newer round).
    with _recall_generation_lock:
        if generation != _recall_generation:
            os.close(dir_fd)
            return
        try:
            for name in os.listdir(dir_fd):
                if name.startswith(".tmp."):
                    continue  # an in-flight temp file from another thread
                try:
                    est = os.lstat(name, dir_fd=dir_fd)
                    if stat.S_ISREG(est.st_mode):
                        os.unlink(name, dir_fd=dir_fd)
                except OSError:
                    continue
        except OSError:
            pass
    now = time.time()
    mem_dir = store.memory_dir()
    try:
        conn = store.get_connection()
    except Exception:
        conn = None
    backend = ""
    try:
        backend = _effective_backend(ctx)
    except Exception:
        backend = "agy"
    inbound_count = len(getattr(ctx, "media_items", ()) or ())
    max_attach = 2 if backend == "pig" else 99
    if backend == "pig":
        max_attach = max(0, min(2, 8 - inbound_count))
    slot = 0
    try:
        for c in cands:
            if not c.get("admitted") or not c.get("rel_path"):
                continue
            # Late-arriving generation: never write into the next turn's dir.
            with _recall_generation_lock:
                if generation != _recall_generation:
                    return
            src = os.path.join(mem_dir, "media", c["rel_path"])
            try:
                st = os.lstat(src)
                if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
                    continue
                if st.st_size > int(getattr(config, "max_inbound_file_bytes", 20 * 1024 * 1024)):
                    continue
                if security.is_sensitive_artifact_path(os.path.realpath(src), session_dir):
                    continue
            except OSError:
                continue
            sha_name = os.path.basename(c["rel_path"])
            # media.rel_path is ``<sha[:2]>/<sha>`` (no extension): derive the
            # safe extension from the archived mime type, not the hex sha.
            mime = ""
            if conn is not None:
                try:
                    mr = conn.execute(
                        "SELECT mime FROM media WHERE sha256 = ?", (sha_name,)
                    ).fetchone()
                    mime = str(mr[0]) if mr else ""
                except Exception:
                    pass
            ext = {
                "image/jpeg": ".jpg", "image/jpg": ".jpg",
                "image/png": ".png", "image/gif": ".gif",
                "image/webp": ".webp",
            }.get(mime.lower(), ".bin")
            stem = sha_name[:12]
            tmp_name = f".tmp.{os.getpid()}.{threading.get_ident()}.{slot}"
            dst_name = f"{slot + 1:02d}_{stem}{ext}"
            try:
                wflags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(tmp_name, wflags, 0o600, dir_fd=dir_fd)
            except OSError:
                continue
            try:
                with open(src, "rb") as rf, os.fdopen(fd, "wb", closefd=True) as wf:
                    while True:
                        chunk = rf.read(1 << 20)
                        if not chunk:
                            break
                        wf.write(chunk)
                # mtime strictly older than the grok scan cutoff; failure =>
                # drop this file (oracle O-5), never os.replace.
                try:
                    os.utime(tmp_name, (now - 60.0, now - 60.0), dir_fd=dir_fd)
                except OSError:
                    os.unlink(tmp_name, dir_fd=dir_fd)
                    continue
                # Re-check generation UNDER THE LOCK immediately before the
                # atomic rename (reviewer #7): a late round must never publish
                # into the next turn's recall/ dir.
                with _recall_generation_lock:
                    if generation != _recall_generation:
                        os.unlink(tmp_name, dir_fd=dir_fd)
                        return
                    os.replace(tmp_name, dst_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            except OSError:
                try:
                    os.unlink(tmp_name, dir_fd=dir_fd)
                except OSError:
                    pass
                continue
            recall_rel = f"recall/{dst_name}"
            c["recall_rel"] = recall_rel
            image_ok = ext in (".jpg", ".jpeg", ".png", ".gif", ".webp")
            c["recall_at"] = image_ok and backend in ("agy", "pig", "codex", "grok") and slot < max_attach
            slot += 1
    finally:
        os.close(dir_fd)


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------
def _format_block(cands: list[dict], dl: _Deadline) -> str:
    header = "[可能相关的历史 · 自动召回 · 仅供参考，可能已过时]"
    lines = [header]
    budget = int(getattr(config, "recall_budget_bytes", 2400))
    if budget <= 0:
        for c in cands:
            c["admitted"] = False
            c["reject_reason"] = "empty_budget"
        return ""
    for c in cands:
        # In vector mode a deadline may expire DURING optional vector/rerank/
        # staging work. Keyword/dHash candidates locked in before that work
        # carry ``_protected`` and must still be rendered (oracle O-5).
        if dl.expired() and not c.get("_protected"):
            c["admitted"] = False
            c["reject_reason"] = "deadline"
            continue
        date = time.strftime("%Y-%m-%d", time.localtime(c["ts"]))
        user = _truncate_utf8(c.get("user_text", ""), _MAX_SNIPPET_USER_BYTES)
        reason = c.get("reason", "")
        head = f"{len(lines)}. {date}（{reason}）你：{user}"
        reply = c.get("reply_text", "")
        if reply:
            head += "  回复要点：" + _truncate_utf8(reply, _MAX_SNIPPET_REPLY_BYTES)
        recall_rel = c.get("recall_rel", "")
        if recall_rel:
            if c.get("recall_at"):
                # Half-width spaces keep ``)`` from gluing to the @token.
                head += f"（历史附图： @{recall_rel} ）"
            else:
                head += f"（媒体路径：{recall_rel}）"
        full = "\n".join(lines + [head])
        if len(full.encode("utf-8")) > budget:
            c["admitted"] = False
            c["reject_reason"] = "empty_budget"
            continue
        lines.append(head)
    if len(lines) <= 1:
        return ""
    return "\n".join(lines)


def _diag_candidate(c: dict) -> dict:
    """Zero-user-text calibration row for ``/recall last``."""
    return {
        "id": c["id"], "turn_id": c["id"],
        "date": time.strftime("%Y-%m-%d", time.localtime(c["ts"])),
        "reason": c.get("diag_reason", c.get("reason", "")),
        "covered_chars": int(c.get("covered_chars", 0)),
        "coverage_ratio": round(float(c.get("coverage_ratio", 0.0)), 3),
        "score": round(float(c["final_score"]), 3),
        "final_score": round(float(c["final_score"]), 3),
        "cosine": round(float(c["cosine"]), 3) if "cosine" in c else None,
        "modality": str(c.get("modality", "")),
        "rerank": str(c.get("rerank", "")),
        "admitted": bool(c["admitted"]),
        "reject_reason": str(c.get("reject_reason", "")),
    }


# ---------------------------------------------------------------------------
# Public provider
# ---------------------------------------------------------------------------
def memory_context_provider(ctx: PromptContext) -> ContextBlock | None:
    """Synchronous provider: returns a bounded optional ContextBlock or None.

    On recall_off, no history, timeout, or any error: zero injection (None).
    INFO logs never contain user content; only counters are recorded.
    """
    global _last_recall
    from .tavern_rp import is_rp_mode_active
    if getattr(ctx, "rp_mode", False) or is_rp_mode_active():
        _last_recall = {"ts": _now(), "injected": False, "reason": "rp_mode", "candidates": []}
        return None
    # v1.19.0: vector path gets a longer per-provider deadline; the default
    # "none" path keeps EXACTLY 1.5s so v1.18.1 scores stay byte-identical.
    vector_on = getattr(config, "embed_provider", "none") != "none"
    if vector_on:
        configured = float(getattr(config, "recall_timeout_s", 3.0) or 3.0)
        # Respect an explicit test monkeypatch of _DEADLINE_S (kept at 1.5 in
        # default prod), otherwise use the configured vector deadline.
        dl = _Deadline(configured if _DEADLINE_S == 1.5 else None)
    else:
        dl = _Deadline()
    generation = _next_recall_generation()
    now = _now()
    _last_recall = {"ts": now, "injected": False, "reason": "", "candidates": []}
    try:
        if not getattr(config, "memory_enabled", False):
            _last_recall["reason"] = "memory_off"
            return None
        if not store.db_exists():
            _last_recall["reason"] = "no_history"
            return None
        meta_recall = store.get_meta("recall_enabled", "on")
        if str(meta_recall).lower() in ("off", "false", "0", "no"):
            _last_recall["reason"] = "recall_off"
            return None
        if dl.expired():
            _last_recall["reason"] = "deadline"
            return None

        conn = store.get_connection()
        epoch = store.current_epoch(conn)
        # Existence gate only: prior-epoch turns are NOT required any more, and
        # a db whose rows are all inside the recent window must still produce
        # ``excluded_recent`` diagnostics.
        if not conn.execute("SELECT 1 FROM turns LIMIT 1").fetchone():
            _last_recall["reason"] = "no_history"
            return None

        excl_turns = max(0, int(getattr(config, "recall_exclude_recent_turns", 10)))
        excl_minutes = max(0, int(getattr(config, "recall_exclude_recent_minutes", 30)))
        win = _build_window(conn, epoch, excl_turns, excl_minutes, now)
        min_coverage = float(
            getattr(config, "recall_min_coverage", _MIN_COVERAGE_RATIO)
        )
        half_life = float(getattr(config, "recall_half_life_days", 90.0))

        total_effective, terms, span_terms = _analyze_query(ctx.user_text)
        # Keyword/dHash admission is LOCKED IN below. These ids must survive
        # any later vector/rerank merge, deadline expiry or staging work.
        keyword_admitted_ids: set[int] = set()
        cands: dict[int, dict] = {}
        if terms:
            text_cands = list(_text_candidates(
                conn, terms, span_terms, total_effective, win, dl,
                now, half_life, min_coverage,
            ))
            if vector_on:
                _annotate_source(text_cands, "keyword", lambda c: c["base_score"])
            for c in text_cands:
                prev = cands.get(c["id"])
                if prev is None or (c["admitted"] and not prev["admitted"]):
                    cands[c["id"]] = c
        keyword_admitted_ids.update(
            c["id"] for c in cands.values() if c["admitted"]
        )
        img_cands = list(_image_candidates(ctx, conn, win, dl, now, half_life))
        if vector_on:
            _annotate_source(img_cands, "image", lambda c: c["base_score"])
        for c in img_cands:
            prev = cands.get(c["id"])
            if prev is None:
                cands[c["id"]] = c
                continue
            # Dual hit: raise final score but never decay twice (reviewer #8a).
            # Snapshot the pre-merge admission state before it is overwritten
            # below, so score merging can compare like-for-like (D1).
            prev_admitted = prev["admitted"]
            admitted = prev["admitted"] or c["admitted"]
            reasons = [
                r for r, ok in ((prev["reason"], prev["admitted"]),
                                (c["reason"], c["admitted"])) if ok and r
            ]
            prev["reason"] = " / ".join(dict.fromkeys(reasons)) if reasons else prev["reason"]
            prev["diag_reason"] = prev["reason"]
            # Carry the dHash source's RRF rank onto the merged candidate.
            if c.get("_rrf"):
                prev.setdefault("_rrf", {}).update(c["_rrf"])
            prev["rel_path"] = prev.get("rel_path") or c.get("rel_path", "")
            prev["admitted"] = admitted
            if admitted:
                prev["reject_reason"] = ""
            else:
                prev["reject_reason"] = (
                    prev["reject_reason"] or c["reject_reason"] or "below_threshold"
                )
            prev["covered_chars"] = max(
                int(prev.get("covered_chars", 0)), int(c.get("covered_chars", 0))
            )
            prev["coverage_ratio"] = max(
                float(prev.get("coverage_ratio", 0.0)),
                float(c.get("coverage_ratio", 0.0)),
            )
            # Merge ordering score by the ORIGINAL admission states (D1): a
            # rejected image's high img_base must not lift an already-admitted
            # text hit. When states differ, an admitted side wins outright so
            # its score is never diluted by a rejected companion.
            if prev_admitted == c["admitted"]:
                prev["final_score"] = max(prev["final_score"], c["final_score"])
            elif c["admitted"]:
                prev["final_score"] = c["final_score"]
            prev["score"] = prev["final_score"]
        # dHash admissions also count as locked-in keyword-tier results.
        keyword_admitted_ids.update(
            c["id"] for c in cands.values() if c["admitted"]
        )

        # --- v1.19.0 vector path ------------------------------------------
        # Steps 1 (keyword/dHash) are already LOCKED IN above. A vector or
        # rerank failure NEVER marks `dl` expired, so we can always fall back
        # to the locked-in candidates (oracle O-4).
        if vector_on and not dl.expired():
            try:
                vec_cands, fuzzy = _vector_candidates(
                    ctx, conn, win, dl, now, half_life,
                )
                verdicts = _rerank_fuzzy(ctx, fuzzy, dl)
                # Annotate the vector source for three-way RRF fusion.
                _annotate_source(
                    list(vec_cands.values()), "vector",
                    lambda c: float(c.get("cosine", 0.0)),
                )
                for tid, vc in vec_cands.items():
                    # A fuzzy candidate is admitted only with an explicit YES.
                    if vc.get("reject_reason") == "fuzzy_rerank":
                        if verdicts.get(str(tid), False):
                            vc["admitted"] = True
                            vc["reject_reason"] = ""
                            vc["rerank"] = "yes"
                        else:
                            vc["admitted"] = False
                            vc["reject_reason"] = "rerank_rejected"
                            vc["rerank"] = "no"
                    prev = cands.get(tid)
                    if prev is None:
                        cands[tid] = vc
                        continue
                    # NEVER replace a locked-in keyword/dHash candidate with a
                    # vector row (reviewer #1 / oracle fatal #1): a vector in
                    # the fuzzy zone with rerank off/NO/timeout must not turn
                    # an already-admitted memory into a rejection. Merge every
                    # field instead of ``cands[tid] = vc``.
                    prev_admitted = bool(prev["admitted"])
                    vc_admitted = bool(vc["admitted"])
                    merged_admitted = prev_admitted or vc_admitted
                    admitted_reasons = [
                        r for r, ok in ((prev.get("reason", ""), prev_admitted),
                                        (vc.get("reason", ""), vc_admitted)) if ok and r
                    ]
                    if admitted_reasons:
                        prev["reason"] = " / ".join(dict.fromkeys(admitted_reasons))
                        prev["diag_reason"] = prev["reason"]
                    prev["admitted"] = merged_admitted
                    if merged_admitted:
                        prev["reject_reason"] = ""
                    else:
                        prev["reject_reason"] = (
                            prev.get("reject_reason") or vc.get("reject_reason")
                            or "below_threshold"
                        )
                    # Keep the keyword-tier rel_path / coverage (do not lose the
                    # archived-media link just because a vector also hit).
                    prev["rel_path"] = prev.get("rel_path") or vc.get("rel_path", "")
                    prev["covered_chars"] = max(
                        int(prev.get("covered_chars", 0)),
                        int(vc.get("covered_chars", 0)),
                    )
                    prev["coverage_ratio"] = max(
                        float(prev.get("coverage_ratio", 0.0)),
                        float(vc.get("coverage_ratio", 0.0)),
                    )
                    # Retain vector diagnostics without ever letting them veto.
                    if "cosine" in vc:
                        prev["cosine"] = vc["cosine"]
                    if vc.get("modality"):
                        prev["modality"] = vc["modality"]
                    if vc.get("rerank"):
                        prev["rerank"] = vc["rerank"]
                    # Only an ADMITTED vector source may enter RRF. A fuzzy
                    # vector left unadmitted (rerank off/NO/timeout) must not
                    # lift a weak keyword hit above a stronger pure-keyword
                    # result and squeeze it out of the default top-3. The
                    # vector's other diagnostics are still retained above.
                    if vc_admitted and vc.get("_rrf"):
                        prev.setdefault("_rrf", {}).update(vc["_rrf"])
                # Three-way RRF re-scores ONLY when the vector path is active;
                # the 'none' path above keeps its exact v1.18.1 scores.
                _apply_rrf(cands, now, half_life)
            except Exception as e:
                # A vector-stage failure leaves keyword/dHash results intact.
                logger.warning("vector recall degraded: %s", type(e).__name__)

        evaluated = list(cands.values())
        ready = sorted(
            (c for c in evaluated if c["admitted"]),
            key=lambda x: (x["final_score"], x["ts"]), reverse=True,
        )
        max_items = int(getattr(config, "recall_max_items", 3))
        selected = ready[:max_items]
        for c in ready[max_items:]:
            c["admitted"] = False
            c["reject_reason"] = "max_items"

        # Stage archived media into the session-local recall/ dir. This is a
        # best-effort step: any failure keeps the pure-text block intact.
        _stage_recalled_media(selected, generation, ctx)

        # Keyword/dHash candidates locked in BEFORE vector/rerank/staging are
        # protected from a deadline that expires during those optional steps
        # (oracle O-5): only NEW vector-only candidates may be dropped.
        # The protected set is taken from the PRE-TRUNCATION candidate pool:
        # deriving it from `selected` alone loses any locked-in keyword hit
        # that a higher-scoring vector squeezed out of the top-max_items slot.
        protected = frozenset(
            c["id"] for c in evaluated
            if c["id"] in keyword_admitted_ids
        ) if vector_on else frozenset()
        for c in selected:
            c["_protected"] = c["id"] in protected
        block_text = _format_block(selected, dl)
        # Final deadline check BEFORE snapshotting diagnostics: if time ran
        # out (possibly after _format_block), every still-admitted candidate
        # must be marked `deadline` so /recall last never shows "admitted"
        # alongside a top-level `deadline` reason (reviewer #4 / oracle S2).
        # Protected keyword/dHash hits are the exception (oracle O-5).
        # Sample once so the branch below and the reason resolution agree (D2).
        timed_out = dl.expired()
        if timed_out:
            # Drop newly-admitted (vector-only) survivors; a locked-in hit
            # survives even if it was truncated out of `selected` by a vector
            # that has just been dropped for the deadline. Restore those
            # truncated keyword/dHash hits from the pre-truncation pool so a
            # stale vector can never turn a keyword recall into an empty block.
            evicted = False
            for c in selected:
                if c["id"] not in protected:
                    if (
                        c["admitted"]
                        or c.get("reject_reason") == "deadline"
                        or c.get("recall_rel")
                    ):
                        evicted = True
                    c["admitted"] = False
                    c["reject_reason"] = "deadline"
                    c["_protected"] = False
                    c.pop("recall_rel", None)
                    c.pop("recall_at", None)
            injected = [c for c in selected if c["admitted"]]
            restored: list[dict] = []
            if vector_on:
                need = max(0, max_items - len(injected))
                if need > 0:
                    eligible_reasons = (
                        ("max_items", "empty_budget") if evicted else ("max_items",)
                    )
                    restored = sorted(
                        (c for c in evaluated
                         if c["id"] in protected and not c["admitted"]
                         and c.get("reject_reason") in eligible_reasons),
                        key=lambda x: (x["final_score"], x["ts"]), reverse=True,
                    )[:need]
                    for c in restored:
                        c["admitted"] = True
                        c["reject_reason"] = ""
                        c["_protected"] = True
                if restored:
                    injected = sorted(
                        injected + restored,
                        key=lambda x: (x["final_score"], x["ts"]), reverse=True,
                    )
            if injected:
                if evicted or restored:
                    for c in injected:
                        c.pop("recall_rel", None)
                        c.pop("recall_at", None)
                    _stage_recalled_media(injected, generation, ctx)
                block_text = _format_block(injected, dl)
                injected = [c for c in injected if c["admitted"]]
        else:
            injected = [c for c in selected if c["admitted"]]

        top = sorted(
            evaluated,
            key=lambda c: (1 if c["admitted"] else 0, c["final_score"],
                           c.get("covered_chars", 0), c["ts"]),
            reverse=True,
        )[:5]
        _last_recall["candidates"] = [_diag_candidate(c) for c in top]

        if not injected:
            rejects = {c["reject_reason"] for c in evaluated if c["reject_reason"]}
            # Strict reverse-stage priority (D2): deadline is terminal, then
            # the later a pipeline stage rejected, the higher its precedence.
            if timed_out or "deadline" in rejects:
                _last_recall["reason"] = "deadline"
            elif "empty_budget" in rejects:
                _last_recall["reason"] = "empty_budget"
            elif "max_items" in rejects:
                _last_recall["reason"] = "max_items"
            elif not terms and not any(
                getattr(m, "kind", "") == "image" for m in ctx.media_items
            ):
                _last_recall["reason"] = "no_query_terms"
            elif "excluded_recent" in rejects:
                _last_recall["reason"] = "excluded_recent"
            elif "below_coverage" in rejects:
                _last_recall["reason"] = "below_coverage"
            else:
                _last_recall["reason"] = "below_threshold"
            return None
        if not block_text:
            _last_recall["reason"] = "empty_budget"
            return None

        _last_recall["injected"] = True
        logger.info(
            "memory_recall injected=%d candidates=%d terms=%d",
            len(injected), len(evaluated), len(terms),
        )
        return ContextBlock(
            text=block_text, source="memory",
            budget_bytes=int(getattr(config, "recall_budget_bytes", 2400)),
            optional=True,
        )
    except asyncio.CancelledError:
        raise
    except Exception as e:
        _last_recall["reason"] = f"error:{type(e).__name__}"
        logger.warning("memory recall failed (isolated): %s", type(e).__name__)
        return None


def get_last_recall() -> dict:
    """Return a copy of the last recall snapshot (no user content in INFO logs)."""
    snapshot = dict(_last_recall)
    snapshot["candidates"] = [dict(c) for c in snapshot.get("candidates", [])]
    return snapshot
