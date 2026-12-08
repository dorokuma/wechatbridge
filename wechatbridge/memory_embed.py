"""L2.6 pluggable embedding, fuzzy-zone rerank and daily token budget (v1.19.0).

Depends only on ``config`` / ``memory_store`` / ``security`` + ``httpx`` and the
stdlib.  All network authentication uses request HEADERS exclusively:
``x-goog-api-key`` for Gemini and ``Authorization: Bearer`` for OpenAI-compatible
endpoints.  A key is NEVER placed in a URL query string, log line or exception
message.  Outbound text is redacted via ``security.redact_sensitive_text``.

The default provider is ``none`` (``NullEmbedder``): zero network calls, zero
side effects, v1.18.1 behaviour.  ``numpy`` is deliberately NOT imported here —
vector encoding uses ``struct`` + stdlib ``math`` so the default install stays
lightweight.
"""

from __future__ import annotations

import base64
import datetime as _dt
import io
import logging
import json
import math
import os
import sqlite3
import stat
import struct
import threading
from typing import Protocol, runtime_checkable
from urllib.parse import urlsplit, urlunsplit

import httpx

from . import memory_store as store
from . import security
from .config import _validate_api_base_url, config

logger = logging.getLogger("wechatbridge.memory.embed")

_EMBED_MAX_TEXT_BYTES = 8192
_GEMINI_IMAGE_MAX_BYTES = 4 * 1024 * 1024
_GEMINI_IMAGE_HARD_MAX_BYTES = 20 * 1024 * 1024
_THUMB_MAX_SIDE = 1024
_RERANK_MAX_ITEMS = 6
_HTTP_TIMEOUT_S = 5.0

# Keep-alive clients are shared across threads (httpx.Client documents this).
_clients_lock = threading.Lock()
_clients: dict[str, httpx.Client] = {}


def _get_client(name: str) -> httpx.Client:
    with _clients_lock:
        client = _clients.get(name)
        if client is None:
            client = httpx.Client(timeout=_HTTP_TIMEOUT_S)
            _clients[name] = client
        return client


def close_http_clients() -> None:
    """Close all shared keep-alive clients (called only after in-flight work drains)."""
    with _clients_lock:
        clients = list(_clients.values())
        _clients.clear()
    for client in clients:
        try:
            client.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# float32 vector encode / decode / normalise
# ---------------------------------------------------------------------------
def l2_normalize(vec) -> list[float] | None:
    """Return a unit-length list of floats, or None for invalid input."""
    try:
        out = [float(x) for x in vec]
    except (TypeError, ValueError, OverflowError):
        return None
    if not out or any(not math.isfinite(x) for x in out):
        return None
    norm = math.sqrt(sum(x * x for x in out))
    if norm < 1e-12:
        return None
    return [x / norm for x in out]


def pack_f32(vec, dim: int) -> bytes | None:
    """Pack a normalised float vector into a little-endian float32 BLOB."""
    unit = l2_normalize(vec)
    if unit is None or len(unit) != int(dim):
        return None
    try:
        return struct.pack(f"<{int(dim)}f", *unit)
    except (struct.error, OverflowError):
        return None


def unpack_f32(blob: bytes, dim: int) -> list[float] | None:
    """Unpack a float32 BLOB and re-normalise it (None on malformed input)."""
    try:
        if len(blob) != int(dim) * 4:
            return None
        return l2_normalize(struct.unpack(f"<{int(dim)}f", bytes(blob)))
    except (struct.error, ValueError, TypeError):
        return None


def unpack_f32_fast(blob: bytes, dim: int) -> tuple[float, ...] | None:
    """Fast read-only unpack of a pre-normalised float32 BLOB (no re-normalise).

    Callers MUST check ``math.isfinite(score)`` after computing the dot product.
    """
    try:
        d = int(dim)
        if d <= 0 or len(blob) != d * 4:
            return None
        return struct.unpack_from(f"<{d}f", blob)
    except (struct.error, ValueError, TypeError):
        return None


@runtime_checkable
class Embedder(Protocol):
    model_id: str
    dim: int
    supports_image: bool

    def embed_text(self, texts: list[str]) -> list[list[float] | None]: ...

    def embed_image(self, path: str, mime: str) -> list[float] | None: ...


class NullEmbedder:
    """Default provider: no network, no vectors (v1.18.1 behaviour)."""

    model_id = ""
    dim = 0
    supports_image = False

    def embed_text(self, texts: list[str]) -> list[list[float] | None]:
        return [None] * len(texts)

    def embed_image(self, path: str, mime: str) -> list[float] | None:
        return None


def _clean_outbound_text(text: str, session_dir: str = "") -> str:
    """Redact live credentials and truncate to a safe UTF-8 byte budget."""
    cleaned = security.redact_sensitive_text(text or "", session_dir=session_dir)
    encoded = cleaned.encode("utf-8")
    if len(encoded) > _EMBED_MAX_TEXT_BYTES:
        cleaned = encoded[:_EMBED_MAX_TEXT_BYTES].decode("utf-8", errors="ignore")
    return cleaned


def _image_inline_data(path: str, mime: str, max_side: int = _THUMB_MAX_SIDE):
    """Return ``(mime, base64)`` for a safe inline image, or None.

    Rejects symlinks, non-regular files and sensitive artifact paths. Native
    JPEG/PNG <= 4 MiB are sent as-is; all other cases (webp/gif/oversized)
    are thumbnailed in memory to <= max_side JPEG via Pillow.
    """
    try:
        if security.is_sensitive_artifact_path(path, ""):
            return None
        # O_NOFOLLOW closes the lstat->open TOCTOU window, and fstat on the
        # SAME fd guarantees the bytes we read come from the checked regular
        # file. fdopen closes the descriptor even on early return / exception.
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        fd_owned = True
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > _GEMINI_IMAGE_HARD_MAX_BYTES:
                return None
            with os.fdopen(fd, "rb", closefd=True) as f:
                # fdopen took ownership of fd; the `with` closes it even when
                # read() raises, so the outer finally must NOT close it again.
                fd_owned = False
                limit = _GEMINI_IMAGE_HARD_MAX_BYTES + 1
                chunks = []
                total = 0
                while total < limit:
                    chunk = f.read(min(65536, limit - total))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                data = chunks[0] if len(chunks) == 1 else b"".join(chunks)
        finally:
            if fd_owned:
                # Non-regular-file early return / fstat or fdopen failure: the
                # descriptor was never handed to fdopen, so close it here.
                os.close(fd)
        if len(data) > _GEMINI_IMAGE_HARD_MAX_BYTES:
            return None
        native = mime.lower() in ("image/jpeg", "image/png")
        if native and len(data) <= _GEMINI_IMAGE_MAX_BYTES:
            return mime.lower(), base64.b64encode(data).decode("ascii")
        try:
            from PIL import Image
        except ImportError:
            return None
        with Image.open(io.BytesIO(data)) as im:
            im.thumbnail((max_side, max_side))
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=85)
            out = buf.getvalue()
        return "image/jpeg", base64.b64encode(out).decode("ascii")
    except Exception as e:
        logger.warning("image inline preparation failed: %s", type(e).__name__)
        return None


def _non_bool_int(val) -> int | None:
    """Parse *val* as a non-negative finite int, rejecting bool and NaN/Inf."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, float) and not math.isfinite(val):
        return None
    return max(0, int(val))


def _token_count_usage(payload) -> int:
    """Best-effort token count from a REST response (zero user content)."""
    try:
        usage = payload.get("usageMetadata") or payload.get("usage") or {}
        if not isinstance(usage, dict):
            return 0
        for key in ("totalTokenCount", "total_tokens", "total_input_tokens"):
            raw = usage.get(key)
            if raw is not None:
                n = _non_bool_int(raw)
                if n is None:
                    return 0
                if n > 0:
                    return n
        inp = _non_bool_int(usage.get("input_tokens"))
        if inp is not None:
            out = _non_bool_int(usage.get("output_tokens"))
            return inp + (out or 0)
    except (AttributeError, TypeError, ValueError, OverflowError):
        pass
    return 0


class GeminiEmbedder:
    """Gemini multimodal embedContent client (header auth, no URL key)."""

    supports_image = True

    def __init__(self, api_key: str, model: str, dim: int, base_url: str):
        self._key = api_key
        self.model_id = (model or "").strip().removeprefix("models/") or "gemini-embedding-2"
        self.dim = int(dim)
        self.base_url = (base_url or "").rstrip("/")

    def _headers(self) -> dict[str, str]:
        # x-goog-api-key is the ONLY authentication channel; no query params.
        return {"x-goog-api-key": self._key, "Content-Type": "application/json"}

    def _post(self, action: str, payload: dict, timeout_s: float):
        url = f"{self.base_url}/models/{self.model_id}:{action}"
        try:
            resp = _get_client("gemini").post(
                url, headers=self._headers(), json=payload, timeout=timeout_s
            )
            resp.raise_for_status()
            return resp.json()
        except httpx.HTTPStatusError as e:
            logger.warning("gemini embed HTTP %s", e.response.status_code)
            return None
        except Exception as e:
            logger.warning("gemini embed failed: %s", type(e).__name__)
            return None

    def _parse(self, payload, timeout_s: float) -> list[float] | None:
        usage = _token_count_usage(payload)
        if usage:
            record_token_usage(usage)
        try:
            values = payload["embedding"]["values"]
        except (KeyError, TypeError):
            return None
        unit = l2_normalize(values)
        if unit is None or len(unit) != self.dim:
            return None
        return unit

    def embed_text(self, texts: list[str], timeout_s: float | None = None) -> list[list[float] | None]:
        out: list[list[float] | None] = []
        effective = _HTTP_TIMEOUT_S if timeout_s is None else min(_HTTP_TIMEOUT_S, max(0.05, timeout_s))
        for text in texts:
            payload = {
                "model": f"models/{self.model_id}",
                "content": {"parts": [{"text": _clean_outbound_text(text)}]},
                "outputDimensionality": self.dim,
            }
            data = self._post("embedContent", payload, effective)
            out.append(self._parse(data, effective) if data else None)
        return out

    def embed_image(self, path: str, mime: str, timeout_s: float | None = None) -> list[float] | None:
        inline = _image_inline_data(path, mime)
        if inline is None:
            return None
        effective = _HTTP_TIMEOUT_S if timeout_s is None else min(_HTTP_TIMEOUT_S, max(0.05, timeout_s))
        payload = {
            "model": f"models/{self.model_id}",
            "content": {"parts": [{"inlineData": {"mimeType": inline[0], "data": inline[1]}}]},
            "outputDimensionality": self.dim,
        }
        data = self._post("embedContent", payload, effective)
        return self._parse(data, effective) if data else None


class OpenAICompatEmbedder:
    """OpenAI-compatible text embedding endpoint (Bearer header; empty key OK)."""

    supports_image = False
    model_id = ""

    def __init__(self, api_key: str, model: str, dim: int, base_url: str):
        self._key = api_key
        self.model_id = (model or "").strip() or "nomic-embed-text"
        self.dim = int(dim)
        self.base_url = (base_url or "").rstrip("/")

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        # An empty key is valid for local Ollama: send NO Authorization header.
        if self._key:
            headers["Authorization"] = f"Bearer {self._key}"
        return headers

    def embed_text(self, texts: list[str], timeout_s: float | None = None) -> list[list[float] | None]:
        effective = _HTTP_TIMEOUT_S if timeout_s is None else min(_HTTP_TIMEOUT_S, max(0.05, timeout_s))
        payload = {
            "model": self.model_id,
            "input": [_clean_outbound_text(t) for t in texts],
            "dimensions": self.dim,
        }
        client = _get_client("openai-embed")
        url = f"{self.base_url}/embeddings"
        data = None
        for attempt_payload in (payload, {k: v for k, v in payload.items() if k != "dimensions"}):
            try:
                resp = client.post(url, headers=self._headers(), json=attempt_payload, timeout=effective)
                if resp.status_code == 400 and attempt_payload is payload and "dimensions" in payload:
                    # Server does not accept dimensions: retry once without it.
                    continue
                resp.raise_for_status()
                data = resp.json()
                break
            except httpx.HTTPStatusError as e:
                logger.warning("openai-embed HTTP %s", e.response.status_code)
                return [None] * len(texts)
            except Exception as e:
                logger.warning("openai-embed failed: %s", type(e).__name__)
                return [None] * len(texts)
        if not data:
            return [None] * len(texts)
        usage = _token_count_usage(data)
        if usage:
            record_token_usage(usage)
        try:
            rows = sorted(data["data"], key=lambda d: d.get("index", 0))
            if len(rows) != len(texts):
                logger.warning("openai-embed returned %d vectors for %d inputs",
                               len(rows), len(texts))
                return [None] * len(texts)
            out: list[list[float] | None] = []
            for row in rows:
                vec = l2_normalize(row["embedding"])
                if vec is None or len(vec) != self.dim:
                    logger.warning("openai-embed returned unexpected dimension")
                    return [None] * len(texts)
                out.append(vec)
            return out
        except (KeyError, TypeError, ValueError):
            return [None] * len(texts)

    def embed_image(self, path: str, mime: str) -> list[float] | None:
        return None


def get_embedder() -> Embedder:
    """Build the embedder for the current config (none => NullEmbedder)."""
    provider = getattr(config, "embed_provider", "none") or "none"
    dim = int(getattr(config, "embed_dim", 768))
    if provider == "gemini":
        return GeminiEmbedder(
            getattr(config, "gemini_api_key", ""),
            getattr(config, "embed_model", "gemini-embedding-2"),
            dim,
            getattr(config, "gemini_base_url", "https://generativelanguage.googleapis.com/v1beta"),
        )
    if provider == "openai-compatible":
        model = getattr(config, "openai_embed_model", "") or "nomic-embed-text"
        return OpenAICompatEmbedder(
            getattr(config, "openai_embed_api_key", ""),
            model,
            dim,
            getattr(config, "openai_embed_base_url", "http://127.0.0.1:11434/v1"),
        )
    return NullEmbedder()


# ---------------------------------------------------------------------------
# Flash-Lite fuzzy-zone batch reranker
# ---------------------------------------------------------------------------
class FlashLiteReranker:
    """One batched generateContent request returning strict JSON YES/NO verdicts."""

    def __init__(self, api_key: str, model: str, base_url: str):
        self._key = api_key
        self.model_id = (model or "").strip().removeprefix("models/") or "gemini-flash-lite-latest"
        self.base_url = (base_url or "").rstrip("/")

    def _headers(self) -> dict[str, str]:
        return {"x-goog-api-key": self._key, "Content-Type": "application/json"}

    def rerank_batch(
        self,
        question: str,
        candidates: list[dict],
        timeout_s: float | None = None,
    ) -> dict[str, bool]:
        """Return ``{turn_id: bool}``; any failure conservatively rejects all.

        A candidate is a dict with ``id`` (turn id), ``user_snippet``,
        ``reply_snippet`` and ``has_image``. Only YES (or boolean True) verdicts
        admit a fuzzy candidate.
        """
        if not candidates:
            return {}
        items = candidates[:_RERANK_MAX_ITEMS]
        # Build the Items JSON with json.dumps (ensure_ascii=False) instead of
        # f-string concatenation: user snippets may contain quotes, backslashes
        # or newlines that break JSON, and Python True/False is not valid JSON.
        items_payload = [
            {
                "id": str(c.get("id", "")),
                "user": _clean_outbound_text(str(c.get("user_snippet", "")))[:200],
                "reply": _clean_outbound_text(str(c.get("reply_snippet", "")))[:200],
                "image": bool(c.get("has_image")),
            }
            for c in items
        ]
        prompt = (
            "Decide whether each historical item is relevant to the current question. "
            'Reply ONLY with a JSON object mapping each id to "YES" or "NO".\n'
            f"Question: {_clean_outbound_text(question)[:500]}\n"
            "Items: " + json.dumps(items_payload, ensure_ascii=False)
        )
        # generateContent takes the model ONLY in the URL path; a top-level
        # "model" key makes the protobuf-JSON parser return HTTP 400.
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.0,
                "maxOutputTokens": 128,
                "responseMimeType": "application/json",
            },
        }
        effective = _HTTP_TIMEOUT_S if timeout_s is None else min(_HTTP_TIMEOUT_S, max(0.05, timeout_s))
        url = f"{self.base_url}/models/{self.model_id}:generateContent"
        try:
            resp = _get_client("gemini").post(
                url, headers=self._headers(), json=payload, timeout=effective
            )
            resp.raise_for_status()
            body = resp.json()
            usage = _token_count_usage(body)
            if usage:
                record_token_usage(usage)
            text = body["candidates"][0]["content"]["parts"][0]["text"]
            parsed = json.loads(text)
            if not isinstance(parsed, dict):
                return {}
        except httpx.HTTPStatusError as e:
            # Log ONLY the HTTP status; never the response body or the key.
            logger.warning("rerank HTTP %s", e.response.status_code)
            return {}
        except Exception as e:
            logger.warning("rerank failed: %s", type(e).__name__)
            return {}
        verdicts: dict[str, bool] = {}
        for c in items:
            tid = str(c.get("id", ""))
            value = parsed.get(tid)
            if value is True or (isinstance(value, str) and value.strip().upper() == "YES"):
                verdicts[tid] = True
        return verdicts


class DecisionReranker:
    """One batched decision request (Gemini Decisions or System One / Clef / Jev)."""

    def __init__(
        self,
        api_key: str,
        model: str = "gemini-decision-1",
        base_url: str = "https://generativelanguage.googleapis.com/v1beta",
        threshold: float = 0.5,
        *,
        model_id: str | None = None,
        protocol: str = "gemini-decisions",
    ):
        proto = (protocol or "gemini-decisions").strip().lower()
        if proto not in ("gemini-decisions", "systemone"):
            raise ValueError(f"Unsupported reranker protocol: {protocol!r}")
        self.protocol = proto
        self._key = (api_key or "").strip() if proto == "systemone" else api_key
        raw_model = model_id if model_id is not None else model
        default_model = "clef" if proto == "systemone" else "gemini-decision-1"
        self.model_id = (raw_model or "").strip().removeprefix("models/") or default_model
        self.base_url = (base_url or "").rstrip("/")
        try:
            thr = float(threshold)
        except (TypeError, ValueError):
            thr = 0.5
        if not math.isfinite(thr) or not (0.05 <= thr <= 0.95):
            thr = 0.5
        self.threshold = thr

    def _headers(self) -> dict[str, str]:
        if self.protocol == "systemone":
            headers = {"Content-Type": "application/json"}
            if self._key:
                headers["Authorization"] = f"Bearer {self._key}"
            return headers
        return {"x-goog-api-key": self._key, "Content-Type": "application/json"}

    def _endpoint_url(self) -> str:
        parts = urlsplit(self.base_url)
        path = parts.path.rstrip("/")
        if self.protocol == "systemone":
            if path.endswith("/systemone") or path.endswith("/ai/run") or "/ai/run/" in path:
                new_path = path
            else:
                new_path = f"{path}/systemone"
        else:
            new_path = f"{path}/decisions"
        return urlunsplit((parts.scheme, parts.netloc, new_path, parts.query, parts.fragment))

    def rerank_batch(
        self,
        question: str,
        candidates: list[dict],
        timeout_s: float | None = None,
    ) -> dict[str, bool]:
        """Return ``{turn_id: bool}``; any failure degrades to ``{}``."""
        if not candidates:
            return {}
        items = candidates[:_RERANK_MAX_ITEMS]
        clean_query = _clean_outbound_text(question)[:500]
        lines = [f"Current query: {clean_query}", "", "Candidates:"]
        questions: dict[str, dict] = {}
        qid_to_orig: dict[str, str] = {}
        for idx, c in enumerate(items):
            qid = f"c{idx}"
            qid_to_orig[qid] = str(c.get("id", ""))
            user_snip = _clean_outbound_text(str(c.get("user_snippet", "")))[:200]
            reply_snip = _clean_outbound_text(str(c.get("reply_snippet", "")))[:200]
            entry = f"[{qid}] user: {user_snip} | reply: {reply_snip}"
            if c.get("has_image"):
                entry += " | [image]"
            lines.append(entry)
            if self.protocol == "systemone":
                questions[qid] = {
                    "type": "noul",
                    "instructions": (
                        f"Is candidate [{qid}] directly relevant to answering the current query? "
                        "Answer true if it directly answers or provides useful historical context; "
                        "false if unrelated or only shares superficial words."
                    ),
                }
            else:
                questions[qid] = {
                    "type": "noul",
                    "instructions": f"Is candidate [{qid}] relevant to answering the current query?",
                    "criteria": {
                        "true_description": "Directly answers or provides useful historical context for the current query.",
                        "false_description": "Unrelated topic or shares only superficial words without answering the query.",
                    },
                }
        context_text = "\n".join(lines)
        effective = _HTTP_TIMEOUT_S if timeout_s is None else min(_HTTP_TIMEOUT_S, max(0.05, timeout_s))
        url = self._endpoint_url()
        if self.protocol == "systemone":
            if urlsplit(url).path.rstrip("/").endswith("/ai/run"):
                payload = {
                    "model": self.model_id,
                    "input": {
                        "state": context_text,
                        "questions": questions,
                    },
                }
            else:
                payload = {
                    "model": self.model_id,
                    "state": context_text,
                    "questions": questions,
                }
            client_name = "systemone"
        else:
            payload = {
                "model": self.model_id,
                "input": context_text,
                "questions": questions,
            }
            client_name = "gemini"
        try:
            resp = _get_client(client_name).post(
                url, headers=self._headers(), json=payload, timeout=effective
            )
            resp.raise_for_status()
            body = resp.json()
        except httpx.HTTPStatusError as e:
            # Log ONLY the HTTP status; never URL, headers, body, or key.
            logger.warning("decision rerank HTTP %s", e.response.status_code)
            return {}
        except Exception as e:
            logger.warning("decision rerank failed: %s", type(e).__name__)
            return {}

        if not isinstance(body, dict):
            return {}
        outer_result = body.get("result")
        data = body
        if isinstance(outer_result, dict):
            inner_result = outer_result.get("result")
            if isinstance(inner_result, dict) and "answers" in inner_result:
                data = inner_result
            elif "answers" in outer_result or "usage" in outer_result:
                data = outer_result
        usage = 0
        for candidate_obj in (data, outer_result, body):
            if isinstance(candidate_obj, dict):
                usage = _token_count_usage(candidate_obj)
                if usage:
                    break
        if usage:
            record_token_usage(usage)

        answers = data.get("answers")
        if not isinstance(answers, dict):
            return {}
        verdicts: dict[str, bool] = {}
        for qid, orig_id in qid_to_orig.items():
            ans = answers.get(qid)
            if not isinstance(ans, dict):
                continue
            prob = ans.get("noul")
            if (
                isinstance(prob, (int, float))
                and not isinstance(prob, bool)
                and math.isfinite(prob)
            ):
                verdicts[orig_id] = float(prob) >= self.threshold
        return verdicts


def get_reranker() -> DecisionReranker | FlashLiteReranker | None:
    """Return a reranker only when enabled and provider configuration is valid."""
    if not getattr(config, "recall_rerank_enabled", False):
        return None
    provider = (getattr(config, "recall_rerank_provider", "auto") or "auto").strip().lower()
    raw_rerank_url = (getattr(config, "recall_rerank_base_url", "") or "").strip()
    rerank_url_configured = bool(
        raw_rerank_url or getattr(config, "recall_rerank_base_url_configured", False)
    )
    if provider == "auto":
        provider = "systemone" if rerank_url_configured else "gemini"

    if provider == "systemone":
        rerank_key = (getattr(config, "recall_rerank_api_key", "") or "").strip()
        validated_url = _validate_api_base_url(
            raw_rerank_url,
            "",
            "WECHATBRIDGE_RECALL_RERANK_BASE_URL",
            require_https_when_remote=bool(rerank_key),
        )
        if not validated_url:
            return None
        raw_model = (
            getattr(config, "recall_rerank_model", "") or ""
        ).strip().removeprefix("models/")
        eff_model = (
            "clef"
            if (not raw_model or raw_model == "gemini-decision-1")
            else raw_model
        )
        return DecisionReranker(
            rerank_key,
            model_id=eff_model,
            base_url=validated_url,
            threshold=getattr(config, "recall_rerank_decision_threshold", 0.5),
            protocol="systemone",
        )

    if provider == "gemini":
        key = getattr(config, "gemini_api_key", "")
        if not key:
            return None
        model_id = (
            getattr(config, "recall_rerank_model", "gemini-decision-1") or "gemini-decision-1"
        ).strip()
        base_url = getattr(
            config, "gemini_base_url", "https://generativelanguage.googleapis.com/v1beta"
        )
        if model_id.removeprefix("models/").startswith("gemini-decision-"):
            return DecisionReranker(
                key,
                model_id=model_id,
                base_url=base_url,
                threshold=getattr(config, "recall_rerank_decision_threshold", 0.5),
                protocol="gemini-decisions",
            )
        return FlashLiteReranker(
            key,
            model_id,
            base_url,
        )

    return None


# ---------------------------------------------------------------------------
# Daily token budget (single BEGIN IMMEDIATE atomic increment, one WARNING/day)
# ---------------------------------------------------------------------------
_warned_days: set[tuple[str, str]] = set()
_warned_lock = threading.Lock()


def _today() -> str:
    return _dt.date.today().isoformat()


def can_spend_tokens(conn) -> bool:
    """True when today's token spend is below the configured daily cap."""
    limit = int(getattr(config, "embed_daily_token_limit", 500000) or 0)
    if limit <= 0:
        return True
    day, used, _ = _read_daily(conn)
    if day != _today():
        return True
    return used < limit


def _read_daily(conn) -> tuple[str, int, int]:
    day = ""
    used = 0
    limit = int(getattr(config, "embed_daily_token_limit", 500000) or 0)
    try:
        day = store.get_meta("embed_tokens_day", "", conn=conn)
        used = int(store.get_meta("embed_tokens_used", "0", conn=conn) or 0)
    except (sqlite3.Error, ValueError):
        pass
    return day, used, limit


def record_token_usage(tokens: int, conn=None) -> bool:
    """Atomically add *tokens* to today's spend; one WARNING when the cap trips.

    Returns True when the increment was recorded. Failure is swallowed (the
    caller degrades to keyword recall) and never propagates into the deadline.
    """
    tokens = max(0, int(tokens or 0))
    try:
        conn = conn or store.get_connection()
        today = _today()
        conn.execute("BEGIN IMMEDIATE")
        try:
            row_day = store.get_meta("embed_tokens_day", "", conn=conn)
            row_used = int(store.get_meta("embed_tokens_used", "0", conn=conn) or 0)
            if row_day != today:
                row_used = 0
            new_used = row_used + tokens
            conn.execute(
                "INSERT OR REPLACE INTO meta(k, v) VALUES ('embed_tokens_day', ?)", (today,)
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta(k, v) VALUES ('embed_tokens_used', ?)",
                (str(new_used),),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    except Exception as e:
        logger.warning("token budget update failed: %s", type(e).__name__)
        return False
    limit = int(getattr(config, "embed_daily_token_limit", 500000) or 0)
    if limit > 0:
        day, used, _ = _read_daily(conn)
        if day == today and used >= limit:
            key = (store.db_path_for_instance(), today)
            with _warned_lock:
                if key not in _warned_days:
                    _warned_days.add(key)
                    logger.warning(
                        "daily embedding token cap reached; degrading to keyword recall"
                    )
    return True


def get_daily_token_stats(conn=None) -> dict:
    """Return ``{day, used, limit}`` for status panels (no user content)."""
    conn = conn or store.get_connection()
    day, used, limit = _read_daily(conn)
    if day != _today():
        used = 0
    return {"day": _today(), "used": used, "limit": limit}
