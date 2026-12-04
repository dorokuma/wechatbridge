"""L3.5 synchronous persistent-memory recall provider (v1.18.0).

Depends on ``config, media, memory_store, prompting, workspace`` only. Runs
inside a worker thread under ``prompting.assemble_prompt`` (2.0s outer timeout)
and enforces its own 1.5s monotonic hard deadline.

Oracle S1/S2 corrections honoured here:

* Query terms are derived from non-overlapping / representative segments of
  cleaned text (NOT naive sliding ``s[i:i+3]`` that inflates hit_count).
* Admission is driven by REAL term coverage + independent non-overlapping hit
  count; BM25 is used only to order already-admitted candidates and NEVER as
  ``b_i / b_max`` in admission (which lets tiny corpora inject any single 3-gram).
* Text < 3 effective chars is skipped entirely; exponential time decay applied.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sqlite3
import time

from . import memory_store as store
from .config import config
from .media import MediaItem
from .prompting import ContextBlock, PromptContext
from .workspace import get_session_dir

logger = logging.getLogger("wechatbridge.memory.recall")

_DEADLINE_S = 1.5
_RECALL_SCORE_THRESHOLD = 0.42
_MAX_QUERY_TERMS = 16
_MAX_CANDIDATES = 32
_MAX_SNIPPET_USER_BYTES = 180
_MAX_SNIPPET_REPLY_BYTES = 320

_PUNCT_RE = re.compile(r"[^\w\u4e00-\u9fff]+", re.UNICODE)
_STOP_SEGS = frozenset({
    "请问", "帮我", "那个", "这个", "一下", "谢谢", "麻烦", "怎么", "什么",
    "为什么", "放哪了", "在哪", "是什么", "好吗", "可以吗", "请", "帮我看看",
})
_STOP_TRIGRAMS = frozenset({
    "请问一", "帮我看", "是什么", "怎么回", "为什么", "谢谢谢", "那个时",
})

_last_recall: dict = {}


# ---------------------------------------------------------------------------
# Deadline helper
# ---------------------------------------------------------------------------
class _Deadline:
    def __init__(self, seconds: float | None = None):
        self.end = time.monotonic() + (_DEADLINE_S if seconds is None else seconds)

    def expired(self) -> bool:
        return time.monotonic() >= self.end


# ---------------------------------------------------------------------------
# Text cleaning + term construction (S1)
# ---------------------------------------------------------------------------
def _strip_noise(text: str) -> str:
    """Strip @paths, URLs and composed prompt scaffolding from user text."""
    if not text:
        return ""
    s = re.sub(r"@[^\s]+", " ", text)
    s = re.sub(r"https?://\S+", " ", s)
    s = re.sub(r"^\[引用消息\].*?(?:\n\n|$)", " ", s, flags=re.S)
    for scaffold in ("请描述这张图片的内容", "请分析这个文件", "请描述图片", "请分析文件"):
        s = s.replace(scaffold, " ")
    return s.strip()


def _build_segments(text: str) -> list[str]:
    """Split cleaned text into effective word segments (CJK runs / ASCII words)."""
    out: list[str] = []
    for piece in _PUNCT_RE.split(text):
        if not piece:
            continue
        # Split a mixed run into CJK-only and ASCII/digit-only chunks.
        for chunk in re.findall(r"[\u4e00-\u9fff]+|[A-Za-z0-9]+", piece):
            if chunk in _STOP_SEGS:
                continue
            out.append(chunk)
    return out


def build_query_terms(text: str) -> list[str]:
    """Build de-duplicated, representative query terms (non-overlapping trigrams).

    * ASCII/digit runs of length >= 3 become one whole word term.
    * CJK runs of length >= 3 are cut into NON-OVERLAPPING 3-char tiles from
      each end (e.g. a 6-char run -> 2 tiles, not 4 overlapping ones).
    * Total effective run length < 3 => no terms (text recall skipped).
    """
    terms: list[str] = []
    seen: set[str] = set()

    def _add(t: str) -> None:
        if t not in seen:
            seen.add(t)
            terms.append(t)

    for seg in _build_segments(_strip_noise(text)):
        if len(terms) >= _MAX_QUERY_TERMS:
            break
        if re.fullmatch(r"[A-Za-z0-9]+", seg):
            if len(seg) >= 3:
                _add(seg.lower())
            continue
        # CJK run
        if len(seg) < 3:
            continue
        # Non-overlapping tiles from the left (the coverage/hit-count base).
        i = 0
        while i + 3 <= len(seg) and len(terms) < _MAX_QUERY_TERMS:
            tri = seg[i:i + 3]
            if tri not in _STOP_TRIGRAMS:
                _add(tri)
            i += 3
        # A 4-5 char run yields only ONE left tile, so a query like
        # "天气怎么样" cannot reach the >=2-terms admission gate even when a
        # historical turn contains that exact phrase (oracle S1). Add the
        # right-edge trigram (de-duplicated) as a second boundary term. Runs
        # of length 3 still produce exactly one term -> still blocked by the
        # len(terms) < 2 gate (S2 preserved).
        if 4 <= len(seg) <= 5 and len(terms) < _MAX_QUERY_TERMS:
            tail = seg[-3:]
            if tail not in _STOP_TRIGRAMS:
                _add(tail)
    return terms[:_MAX_QUERY_TERMS]


def _count_independent_hits(terms: list[str], text: str) -> int:
    """Count how many distinct query terms occur in *text* (real coverage)."""
    if not text:
        return 0
    low = text.lower()
    return sum(1 for t in terms if t in low)


def _truncate_utf8(text: str, budget: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= budget:
        return text
    return encoded[:budget].decode("utf-8", errors="ignore")


def _decay(ts: float, half_life_days: float, now: float) -> float:
    days = max(0.0, (now - ts) / 86400.0)
    return 0.5 ** (days / max(half_life_days, 1e-6))


# ---------------------------------------------------------------------------
# Candidate collection
# ---------------------------------------------------------------------------
def _text_candidates(conn: sqlite3.Connection, terms: list[str], epoch: int,
                     dl: _Deadline) -> list[dict]:
    """Return candidate rows with independent-hit coverage (S1/S2 safe)."""
    if not terms or dl.expired():
        return []
    rows: list[tuple] = []
    fts_ok = store.fts_trigram_available()
    if fts_ok:
        try:
            expr = " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)
            rows = conn.execute(
                "SELECT t.id, t.ts, t.epoch, t.user_text, t.reply_text, "
                "bm25(turns_fts, 2.0, 1.0) AS raw FROM turns_fts "
                "JOIN turns t ON turns_fts.rowid = t.id "
                "WHERE turns_fts MATCH ? AND t.epoch < ? "
                "ORDER BY raw ASC, t.ts DESC LIMIT ?",
                (expr, epoch, _MAX_CANDIDATES),
            ).fetchall()
        except sqlite3.Error:
            fts_ok = False
    if not fts_ok:
        like_parts = []
        args: list = [epoch]
        for t in terms:
            escaped = t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like_parts.append("(user_text LIKE ? ESCAPE '\\' OR reply_text LIKE ? ESCAPE '\\')")
            args.extend([f"%{escaped}%", f"%{escaped}%"])
        args.append(_MAX_CANDIDATES)
        try:
            rows = conn.execute(
                "SELECT id, ts, epoch, user_text, reply_text, 0.0 FROM turns "
                "WHERE epoch < ? AND (" + " OR ".join(like_parts) + ") "
                "ORDER BY ts DESC LIMIT ?",
                args,
            ).fetchall()
        except sqlite3.Error:
            return []

    raw_scores = [abs(float(r[5])) for r in rows]
    b_max = max(raw_scores) if raw_scores else 0.0
    out: list[dict] = []
    for r in rows:
        tid, ts, ep, user_text, reply_text, raw = r
        # Distinct-term coverage over BOTH columns: a term appearing in both
        # still counts once (removed the dead double-count line).
        combined = f"{user_text}\n{reply_text}"
        hits = _count_independent_hits(terms, combined)
        coverage = hits / len(terms) if terms else 0.0
        # S2 hard admission: a single 3-gram must NEVER auto-inject; require
        # >=2 distinct query terms, >=2 independent non-overlapping hits and
        # conservative coverage. b_i/b_max never decides admission.
        if len(terms) < 2 or hits < 2 or coverage < 0.34:
            continue
        # BM25 only orders admitted candidates; a mild rank term (never used
        # for admission) breaks ties.
        rank = (abs(float(raw)) / b_max) if b_max > 0 else 0.0
        lex = min(1.0, 0.60 * coverage + 0.30 * min(1.0, hits / 3.0) + 0.10 * rank)
        out.append({
            "id": tid, "ts": ts, "epoch": ep, "user_text": user_text,
            "reply_text": reply_text, "reason": "关键词相关", "hits": hits,
            "coverage": coverage, "score": lex, "rank": rank,
        })
    return out


def _image_candidates(ctx: PromptContext, conn: sqlite3.Connection, epoch: int,
                      dl: _Deadline, now: float) -> list[dict]:
    """Find historical images matching an inbound image via exact sha or dHash."""
    out: list[dict] = []
    hamming_cap = int(getattr(config, "recall_image_hamming", 6))
    for item in ctx.media_items:
        if dl.expired():
            break
        if getattr(item, "kind", "") != "image":
            continue
        sha = getattr(item, "sha256", "") or ""
        inbound_hash = store.compute_image_dhash(item.local_path) if getattr(item, "local_path", "") else ""
        if not sha and not inbound_hash:
            continue
        rows = conn.execute(
            "SELECT m.sha256, m.dhash, m.rel_path, t.id, t.ts, t.epoch, "
            "t.user_text, t.reply_text "
            "FROM media m JOIN turn_media tm ON tm.sha256 = m.sha256 "
            "JOIN turns t ON t.id = tm.turn_id WHERE t.epoch < ?",
            (epoch,),
        ).fetchall()
        for msha, dhash, rel_path, tid, ts, tep, user_text, reply_text in rows:
            if dl.expired():
                break
            dist = 0 if (sha and sha == msha) else (
                store.hamming_hex(inbound_hash, dhash) if inbound_hash and dhash else 65
            )
            if dist <= hamming_cap:
                decay = _decay(ts, float(getattr(config, "recall_half_life_days", 90.0)), now)
                score = 0.85 * (1.0 - dist / 16.0) + 0.15 * decay
                out.append({
                    "id": tid, "ts": ts, "epoch": tep, "user_text": user_text,
                    "reply_text": reply_text, "reason": "同一张图片", "dist": dist,
                    "score": score, "rel_path": rel_path,
                })
    return out


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------
def _format_block(cands: list[dict], dl: _Deadline) -> str:
    header = "[可能相关的历史 · 自动召回 · 仅供参考，可能已过时]"
    lines = [header]
    budget = int(getattr(config, "recall_budget_bytes", 2400))
    if budget <= 0:
        return ""
    mem_dir = store.memory_dir()
    for i, c in enumerate(cands, 1):
        if dl.expired():
            break
        date = time.strftime("%Y-%m-%d", time.localtime(c["ts"]))
        user = _truncate_utf8(c.get("user_text", ""), _MAX_SNIPPET_USER_BYTES)
        reason = c.get("reason", "")
        head = f"{i}. {date}（{reason}）你：{user}"
        reply = c.get("reply_text", "")
        if reply:
            head += "  回复要点：" + _truncate_utf8(reply, _MAX_SNIPPET_REPLY_BYTES)
        rel = c.get("rel_path", "")
        if rel and os.path.isfile(os.path.join(mem_dir, "media", rel)):
            head += f"（媒体路径：memory/media/{rel}）"
        # Conservative byte check on the FULL block (header + newline joins +
        # this candidate). Never emit a header-only empty shell (oracle S4).
        full = "\n".join(lines + [head])
        if len(full.encode("utf-8")) > budget:
            break
        lines.append(head)
    if len(lines) <= 1:
        return ""
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Public provider
# ---------------------------------------------------------------------------
def memory_context_provider(ctx: PromptContext) -> ContextBlock | None:
    """Synchronous provider: returns a bounded optional ContextBlock or None.

    On recall_off, no history, timeout, or any error: zero injection (None).
    INFO logs never contain user content; only counters are recorded.
    """
    global _last_recall
    dl = _Deadline()
    now = time.time()
    _last_recall = {"ts": now, "injected": False, "reason": "", "candidates": []}
    try:
        if not getattr(config, "memory_enabled", False):
            _last_recall["reason"] = "memory_off"
            return None
        # Cold start: no db yet -> zero injection, no empty db creation and no
        # error log (reviewer #3).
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
        epoch = store.current_epoch()
        if epoch <= 1:
            _last_recall["reason"] = "no_prior_epoch"
            return None
        # Cheap existence gate: no prior-epoch turns => nothing to recall.
        conn = store.get_connection()
        has_prior = conn.execute(
            "SELECT 1 FROM turns WHERE epoch < ? LIMIT 1", (epoch,)
        ).fetchone()
        if not has_prior:
            _last_recall["reason"] = "no_history"
            return None

        terms = build_query_terms(ctx.user_text)
        cands: dict[int, dict] = {}
        half_life = float(getattr(config, "recall_half_life_days", 90.0))
        if terms:
            for c in _text_candidates(conn, terms, epoch, dl):
                # Decay text scores ONCE, before any image merge.
                c["score"] = c["score"] * _decay(c["ts"], half_life, now)
                cands[c["id"]] = c
        for c in _image_candidates(ctx, conn, epoch, dl, now):
            # Image score already includes its own decay factor; never decay
            # again after merging (reviewer #8a: double-decay of dual hits).
            if c["id"] in cands:
                merged = cands[c["id"]]
                reasons = [r for r in (merged.get("reason"), c.get("reason")) if r]
                merged["reason"] = " / ".join(dict.fromkeys(reasons))
                merged["rel_path"] = merged.get("rel_path") or c.get("rel_path", "")
                merged["score"] = max(merged["score"], c["score"])
            else:
                cands[c["id"]] = c

        # Filter by conservative threshold (no second decay here).
        ready: list[dict] = []
        for c in cands.values():
            if dl.expired():
                break
            if c["score"] >= _RECALL_SCORE_THRESHOLD:
                ready.append(c)
        ready.sort(key=lambda x: (x["score"], x["ts"]), reverse=True)
        max_items = int(getattr(config, "recall_max_items", 3))
        ready = ready[:max_items]

        _last_recall["candidates"] = [
            {"id": c["id"], "reason": c.get("reason", ""), "score": round(c["score"], 3)}
            for c in ready
        ]
        if not ready:
            _last_recall["reason"] = "below_threshold"
            return None
        block_text = _format_block(ready, dl)
        if not block_text:
            _last_recall["reason"] = "empty_budget"
            return None
        if dl.expired():
            _last_recall["reason"] = "deadline"
            return None
        _last_recall["injected"] = True
        logger.info(
            "memory_recall injected=%d candidates=%d terms=%d",
            len(ready), len(ready), len(terms),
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
    snapshot = _last_recall
    return dict(snapshot)
