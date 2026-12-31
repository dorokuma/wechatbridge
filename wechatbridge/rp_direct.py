"""Direct RP LLM transport (Gemini official REST & OpenAI-compatible / magpie).

Pure Python ``httpx`` client paired with ``tavern_bridge_cli.mjs`` local
protocol commands (``assemble-direct-messages`` and ``commit-direct-turn``).
Never embeds API keys in URL queries, logs, or user-facing error cards.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from .formatting import _strip_file_links, format_error, format_info
from .prefs import (
    KNOWN_RP_EFFORTS,
    KNOWN_RP_PROVIDERS,
    RP_DIRECT_PROVIDERS,
    load_prefs,
    mask_secret,
)
from .result import ErrorCategory, RunResult, RunStatus

logger = logging.getLogger("wechatbridge.rp_direct")

DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com"
DEFAULT_GEMINI_MODEL = "gemini-2.5-pro"
DEFAULT_MAX_OUTPUT_TOKENS = 8192

_GEMINI_SAFETY_CATEGORIES = (
    "HARM_CATEGORY_HARASSMENT",
    "HARM_CATEGORY_HATE_SPEECH",
    "HARM_CATEGORY_SEXUALLY_EXPLICIT",
    "HARM_CATEGORY_DANGEROUS_CONTENT",
)

_GEMINI_25_THINKING_BUDGETS = {
    "off": 0,
    "low": 2048,
    "medium": 8192,
    "high": 16384,
}

_RETRYABLE_STATUS_CODES = frozenset({429, 502, 503, 504})
_MAX_RETRIES = 2
_RETRY_BASE_DELAY_S = 1.0
_MAX_RETRY_AFTER_S = 30.0

_HTTP_TIMEOUT = httpx.Timeout(connect=15.0, read=180.0, write=30.0, pool=15.0)
_TEST_TIMEOUT = httpx.Timeout(connect=10.0, read=30.0, write=15.0, pool=10.0)

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_VERSIONED_PATH_RE = re.compile(r"(?:^|/)v\d+(?:/|$)|/beta(?:/|$)", re.IGNORECASE)
_GEMINI_3_RE = re.compile(r"gemini[-_]?3(?:[.\-_]|$)", re.IGNORECASE)

# Secret redaction patterns for logs & user-facing diagnostics.
_SECRET_PATTERNS = (
    (re.compile(r"(Bearer\s+)[^\s,;\"']+", re.IGNORECASE), r"\1***"),
    (re.compile(r"(x-goog-api-key\s*[:=]\s*)[^\s,;\"']+", re.IGNORECASE), r"\1***"),
    (re.compile(r"([?&](?:key|api_key|apikey|token|access_token)=)[^&\s\"']+", re.IGNORECASE), r"\1***"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{12,}\b"), lambda m: mask_secret(m.group(0))),
    (re.compile(r"\bsk-[0-9A-Za-z_\-]{10,}\b"), lambda m: mask_secret(m.group(0))),
)


@dataclass(frozen=True)
class ResolvedRpApiConfig:
    provider: str
    base_url: str
    base_url_source: str
    api_key: str
    api_key_source: str
    model: str
    model_source: str
    effort: str
    effort_source: str


class DirectRpApiError(Exception):
    """Structured error from direct RP API calls with redacted user message."""

    def __init__(
        self,
        message: str,
        *,
        status: RunStatus = RunStatus.ERROR,
        category: ErrorCategory = ErrorCategory.UNKNOWN,
        http_status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.category = category
        self.http_status = http_status


def redact_secrets(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    """Redact API keys, Bearer headers, and query keys from any text."""
    result = str(text or "")
    for secret in extra_secrets:
        s = (secret or "").strip()
        if s and len(s) >= 6:
            result = result.replace(s, mask_secret(s))
    for pattern, repl in _SECRET_PATTERNS:
        result = pattern.sub(repl, result)
    return result


def validate_api_url(url: str) -> str:
    """Validate an API base URL: http(s) only, no embedded credentials or control chars."""
    raw = (url or "").strip()
    if not raw:
        raise ValueError("URL 不能为空。")
    if _CONTROL_CHAR_RE.search(raw) or any(ch.isspace() for ch in raw):
        raise ValueError("URL 不能包含空白或控制字符。")
    parsed = urlsplit(raw)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError("仅支持 http:// 或 https:// 开头的 URL。")
    if not parsed.hostname:
        raise ValueError("URL 缺少有效主机名。")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("禁止在 URL 中内嵌用户名或密码凭据，请改用 `/rp api key` 配置。")
    if parsed.query or parsed.fragment:
        raise ValueError("URL 不应包含查询参数或锚点（API Key 会通过请求头安全发送）。")
    if parsed.scheme.lower() == "http" and not _is_loopback_url(raw):
        raise ValueError("非回环地址必须使用 https://，禁止以明文 http:// 发送 API Key。")
    return raw.rstrip("/")


def _is_loopback_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").strip().lower()
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def normalize_openai_completions_url(base_url: str) -> str:
    """Normalize an OpenAI-compatible / magpie URL to a chat/completions endpoint."""
    cleaned = validate_api_url(base_url)
    parsed = urlsplit(cleaned)
    path = (parsed.path or "").rstrip("/")
    lower_path = path.lower()
    if lower_path.endswith("/chat/completions"):
        return cleaned
    if lower_path.endswith("/chat"):
        return f"{cleaned}/completions"
    if _VERSIONED_PATH_RE.search(lower_path):
        return f"{cleaned}/chat/completions"
    return f"{cleaned}/v1/chat/completions"


def build_gemini_endpoint(base_url: str, model: str) -> str:
    """Build Gemini official REST generateContent endpoint (no key in query)."""
    cleaned = validate_api_url(base_url or DEFAULT_GEMINI_BASE_URL)
    clean_model = (model or DEFAULT_GEMINI_MODEL).strip()
    if clean_model.startswith("models/"):
        clean_model = clean_model[len("models/"):]
    if not clean_model or _CONTROL_CHAR_RE.search(clean_model) or "/" in clean_model:
        raise ValueError("无效的 Gemini 模型名。")
    encoded_model = quote(clean_model, safe="._-")
    parsed = urlsplit(cleaned)
    lower_path = (parsed.path or "").rstrip("/").lower()
    if lower_path.endswith("/v1beta") or lower_path.endswith("/v1"):
        return f"{cleaned}/models/{encoded_model}:generateContent"
    return f"{cleaned}/v1beta/models/{encoded_model}:generateContent"


def _env_str(name: str) -> str:
    val = os.environ.get(name, "")
    if not isinstance(val, str):
        return ""
    return _CONTROL_CHAR_RE.sub("", val).strip()


def _resolve_effort(slot_effort: str) -> tuple[str, str]:
    e = (slot_effort or "").strip().lower()
    if e in KNOWN_RP_EFFORTS and e:
        return e, "配置"
    env_e = _env_str("WECHATBRIDGE_RP_THINKING").lower()
    if env_e in KNOWN_RP_EFFORTS and env_e:
        return env_e, "环境变量 WECHATBRIDGE_RP_THINKING"
    return "", "默认"


def resolve_rp_api_config(
    prefs: dict | None = None,
    *,
    provider: str | None = None,
) -> ResolvedRpApiConfig:
    """Resolve effective RP API config with prefs-first, env-fallback precedence."""
    p = prefs if isinstance(prefs, dict) else load_prefs()
    rp_api = p.get("rp_api") if isinstance(p.get("rp_api"), dict) else {}

    chosen = (provider or rp_api.get("provider") or "").strip().lower()
    if chosen not in KNOWN_RP_PROVIDERS:
        env_prov = _env_str("WECHATBRIDGE_RP_PROVIDER").lower()
        chosen = env_prov if env_prov in KNOWN_RP_PROVIDERS else "agy"

    slot = rp_api.get(chosen) if isinstance(rp_api.get(chosen), dict) else {}
    slot_url = str(slot.get("base_url") or "").strip()
    slot_key = str(slot.get("api_key") or "").strip()
    slot_model = str(slot.get("model") or "").strip()
    slot_effort = str(slot.get("effort") or "").strip()
    effort, effort_src = _resolve_effort(slot_effort)

    if chosen == "gemini":
        if slot_url:
            base_url, base_url_src = slot_url, "配置"
        elif _env_str("WECHATBRIDGE_RP_GEMINI_BASE_URL"):
            base_url = _env_str("WECHATBRIDGE_RP_GEMINI_BASE_URL")
            base_url_src = "环境变量 WECHATBRIDGE_RP_GEMINI_BASE_URL"
        else:
            base_url, base_url_src = DEFAULT_GEMINI_BASE_URL, "默认"

        if slot_key:
            api_key, api_key_src = slot_key, "配置"
        elif _env_str("WECHATBRIDGE_RP_GEMINI_API_KEY"):
            api_key = _env_str("WECHATBRIDGE_RP_GEMINI_API_KEY")
            api_key_src = "环境变量 WECHATBRIDGE_RP_GEMINI_API_KEY"
        elif _env_str("GEMINI_API_KEY"):
            api_key = _env_str("GEMINI_API_KEY")
            api_key_src = "环境变量 GEMINI_API_KEY"
        else:
            api_key, api_key_src = "", "未设置"

        if slot_model:
            model, model_src = slot_model, "配置"
        elif _env_str("WECHATBRIDGE_RP_GEMINI_MODEL"):
            model = _env_str("WECHATBRIDGE_RP_GEMINI_MODEL")
            model_src = "环境变量 WECHATBRIDGE_RP_GEMINI_MODEL"
        else:
            model, model_src = DEFAULT_GEMINI_MODEL, "默认"

        return ResolvedRpApiConfig(
            provider="gemini",
            base_url=base_url,
            base_url_source=base_url_src,
            api_key=api_key,
            api_key_source=api_key_src,
            model=model,
            model_source=model_src,
            effort=effort,
            effort_source=effort_src,
        )

    if chosen == "openai":
        if slot_url:
            base_url, base_url_src = slot_url, "配置"
        elif _env_str("WECHATBRIDGE_RP_OPENAI_BASE_URL"):
            base_url = _env_str("WECHATBRIDGE_RP_OPENAI_BASE_URL")
            base_url_src = "环境变量 WECHATBRIDGE_RP_OPENAI_BASE_URL"
        else:
            base_url, base_url_src = "", "未设置"

        if slot_key:
            api_key, api_key_src = slot_key, "配置"
        elif _env_str("WECHATBRIDGE_RP_OPENAI_API_KEY"):
            api_key = _env_str("WECHATBRIDGE_RP_OPENAI_API_KEY")
            api_key_src = "环境变量 WECHATBRIDGE_RP_OPENAI_API_KEY"
        else:
            api_key, api_key_src = "", "未设置"

        if slot_model:
            model, model_src = slot_model, "配置"
        elif _env_str("WECHATBRIDGE_RP_OPENAI_MODEL"):
            model = _env_str("WECHATBRIDGE_RP_OPENAI_MODEL")
            model_src = "环境变量 WECHATBRIDGE_RP_OPENAI_MODEL"
        else:
            model, model_src = "", "未设置"

        return ResolvedRpApiConfig(
            provider="openai",
            base_url=base_url,
            base_url_source=base_url_src,
            api_key=api_key,
            api_key_source=api_key_src,
            model=model,
            model_source=model_src,
            effort=effort,
            effort_source=effort_src,
        )

    return ResolvedRpApiConfig(
        provider="agy",
        base_url="",
        base_url_source="默认",
        api_key="",
        api_key_source="默认",
        model="",
        model_source="默认",
        effort="",
        effort_source="默认",
    )


def _validate_resolved_config(cfg: ResolvedRpApiConfig) -> str | None:
    """Return a Chinese diagnostic hint if config is incomplete, else None."""
    if cfg.provider not in RP_DIRECT_PROVIDERS:
        return "当前 RP 引擎为 `agy`，请先用 `/rp engine gemini` 或 `/rp engine openai` 切换到直连引擎。"
    missing: list[str] = []
    if cfg.provider == "openai":
        if not cfg.base_url:
            missing.append("接口地址：`/rp api url <URL>`")
        if not cfg.model:
            missing.append("模型名：`/rp model <模型名>`")
    if not cfg.api_key:
        missing.append("API Key：`/rp api key <KEY>`")
    if missing:
        return "直连配置不完整，请先补充：\n" + "\n".join(f"- {item}" for item in missing)
    try:
        if cfg.provider == "gemini":
            build_gemini_endpoint(cfg.base_url, cfg.model)
        else:
            normalize_openai_completions_url(cfg.base_url)
    except ValueError as exc:
        return f"接口配置无效：{exc}"
    return None


def _coerce_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _coerce_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _build_gemini_thinking_config(model: str, effort: str) -> dict[str, Any] | None:
    """Map effort to Gemini 2.5 thinkingBudget or Gemini 3 thinkingLevel."""
    e = (effort or "").strip().lower()
    lower_model = (model or "").lower()
    is_g3 = bool(_GEMINI_3_RE.search(lower_model))
    is_flash_or_lite = ("flash" in lower_model) or ("lite" in lower_model)
    if is_g3:
        if e in ("low", "medium", "high"):
            return {"thinkingLevel": e.upper(), "includeThoughts": True}
        if e == "off" and is_flash_or_lite:
            return {"thinkingLevel": "MINIMAL", "includeThoughts": False}
        return None
    if e == "off":
        # gemini-2.5-pro forbids thinkingBudget=0 (400 INVALID_ARGUMENT); only flash/lite allows 0.
        if is_flash_or_lite:
            return {"thinkingBudget": 0}
        return None
    if e in ("low", "medium", "high"):
        return {
            "thinkingBudget": _GEMINI_25_THINKING_BUDGETS[e],
            "includeThoughts": True,
        }
    return None


def build_gemini_payload(
    messages: list[dict[str, Any]],
    *,
    model: str,
    effort: str = "",
    sampling: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Convert structured role/content messages to Gemini generateContent payload."""
    sampling = sampling if isinstance(sampling, dict) else {}
    system_chunks: list[str] = []
    contents: list[dict[str, Any]] = []
    seen_non_system = False

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").strip().lower()
        content = msg.get("content")
        if not isinstance(content, str) or not content:
            continue
        if role == "system" and not seen_non_system:
            system_chunks.append(content)
            continue
        seen_non_system = True
        gem_role = "model" if role == "assistant" else "user"
        if contents and contents[-1]["role"] == gem_role:
            contents[-1]["parts"].append({"text": content})
        else:
            contents.append({"role": gem_role, "parts": [{"text": content}]})

    # Gemini official API rejects contents ending with role="model". Fold any
    # trailing assistant prefill into the preceding user turn as a prefix cue.
    if contents and contents[-1]["role"] == "model":
        trailing = contents.pop()
        prefill_cue = "".join(
            p.get("text", "") for p in trailing.get("parts", []) if isinstance(p, dict)
        ).strip()
        if not contents:
            contents.append({"role": "user", "parts": [{"text": "继续"}]})
        if prefill_cue:
            cue_text = f"[回复开头指引：请直接以如下内容作为开头自然续写]\n{prefill_cue}"
            if contents[-1]["role"] == "user":
                contents[-1]["parts"].append({"text": cue_text})
            else:
                contents.append({"role": "user", "parts": [{"text": cue_text}]})

    if not contents:
        contents = [{"role": "user", "parts": [{"text": "继续"}]}]
    elif contents[0]["role"] == "model":
        contents.insert(0, {"role": "user", "parts": [{"text": "继续"}]})

    gen_cfg: dict[str, Any] = {}
    temp = _coerce_float(sampling.get("temperature"))
    if temp is not None:
        gen_cfg["temperature"] = temp
    top_p = _coerce_float(sampling.get("topP") if "topP" in sampling else sampling.get("top_p"))
    if top_p is not None:
        gen_cfg["topP"] = top_p
    top_k = _coerce_int(sampling.get("topK") if "topK" in sampling else sampling.get("top_k"))
    if top_k is not None and top_k > 0:
        gen_cfg["topK"] = top_k
    max_tok = _coerce_int(
        sampling.get("maxTokens")
        if "maxTokens" in sampling
        else sampling.get("max_tokens", sampling.get("maxOutputTokens"))
    )
    gen_cfg["maxOutputTokens"] = max_tok if (max_tok is not None and max_tok > 0) else DEFAULT_MAX_OUTPUT_TOKENS

    thinking_cfg = _build_gemini_thinking_config(model, effort)
    if thinking_cfg is not None:
        gen_cfg["thinkingConfig"] = thinking_cfg
        budget = thinking_cfg.get("thinkingBudget")
        if isinstance(budget, int) and budget > 0:
            gen_cfg["maxOutputTokens"] = min(65536, max(gen_cfg["maxOutputTokens"], budget + 4096))

    payload: dict[str, Any] = {
        "contents": contents,
        "safetySettings": [
            {"category": cat, "threshold": "BLOCK_NONE"} for cat in _GEMINI_SAFETY_CATEGORIES
        ],
        "generationConfig": gen_cfg,
    }
    if system_chunks:
        payload["systemInstruction"] = {
            "parts": [{"text": "\n\n".join(system_chunks)}]
        }
    return payload


def parse_gemini_response(data: dict[str, Any]) -> tuple[str, str]:
    """Extract (text, thought) from Gemini generateContent JSON response."""
    if not isinstance(data, dict):
        raise DirectRpApiError("Gemini 返回了无效的响应格式。", category=ErrorCategory.UNKNOWN)

    feedback = data.get("promptFeedback")
    if isinstance(feedback, dict) and feedback.get("blockReason"):
        reason = str(feedback.get("blockReason"))
        raise DirectRpApiError(
            f"Gemini 拦截了本次请求（blockReason={reason}）。",
            category=ErrorCategory.PERMISSION,
        )

    candidates = data.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise DirectRpApiError("Gemini 未返回任何候选内容。", category=ErrorCategory.UNKNOWN)

    cand = candidates[0] if isinstance(candidates[0], dict) else {}
    finish_reason = str(cand.get("finishReason") or "").strip().upper()
    content = cand.get("content") if isinstance(cand.get("content"), dict) else {}
    parts = content.get("parts") if isinstance(content.get("parts"), list) else []

    text_chunks: list[str] = []
    thought_chunks: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        p_text = part.get("text")
        if not isinstance(p_text, str) or not p_text:
            continue
        if part.get("thought") is True:
            thought_chunks.append(p_text)
        else:
            text_chunks.append(p_text)

    reply_text = "".join(text_chunks).strip()
    thought_text = "\n".join(thought_chunks).strip()

    if not reply_text:
        if finish_reason in ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII"):
            raise DirectRpApiError(
                f"Gemini 输出被安全策略拦截（finishReason={finish_reason}）。",
                category=ErrorCategory.PERMISSION,
            )
        if finish_reason:
            raise DirectRpApiError(
                f"Gemini 未输出有效正文（finishReason={finish_reason}）。",
                category=ErrorCategory.UNKNOWN,
            )
        raise DirectRpApiError("Gemini 返回了空回复。", category=ErrorCategory.UNKNOWN)

    return reply_text, thought_text


_GENERIC_UNSUPPORTED_FIELD_TOKENS = (
    "unknown",
    "unexpected",
    "unrecognized",
    "unsupported",
    "extra_forbidden",
    "extra field",
    "extra_field",
    "extra inputs",
    "additional properties",
    "not permitted",
)


def build_openai_payload(
    messages: list[dict[str, Any]],
    *,
    model: str,
    effort: str = "",
    sampling: dict[str, Any] | None = None,
    request_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build OpenAI Chat Completions payload (compatible with magpie / proxies)."""
    if isinstance(request_payload, dict) and request_payload:
        # Preserve SPreset-rewritten payload intact (messages with tool_calls /
        # tool_call_id / role=tool / thoughtSignature / extra_content, tools,
        # tool_choice, toolConfig, stop, etc.) without re-injecting stripped fields
        # such as reasoning_effort.
        payload = dict(request_payload)
        payload["model"] = model
        payload["stream"] = False
        existing_msgs = payload.get("messages")
        if not isinstance(existing_msgs, list) or not existing_msgs:
            fallback_msgs = [dict(m) for m in messages if isinstance(m, dict)]
            payload["messages"] = fallback_msgs or [{"role": "user", "content": "继续"}]
        return payload

    sampling = sampling if isinstance(sampling, dict) else {}
    clean_msgs = [
        {"role": str(m.get("role") or "user"), "content": str(m.get("content") or "")}
        for m in messages
        if isinstance(m, dict) and isinstance(m.get("content"), str) and m.get("content")
    ]
    if not clean_msgs:
        clean_msgs = [{"role": "user", "content": "继续"}]

    payload: dict[str, Any] = {
        "model": model,
        "messages": clean_msgs,
        "stream": False,
    }
    temp = _coerce_float(sampling.get("temperature"))
    if temp is not None:
        payload["temperature"] = temp
    top_p = _coerce_float(sampling.get("topP") if "topP" in sampling else sampling.get("top_p"))
    if top_p is not None:
        payload["top_p"] = top_p
    max_tok = _coerce_int(
        sampling.get("maxTokens") if "maxTokens" in sampling else sampling.get("max_tokens")
    )
    if max_tok is not None and max_tok > 0:
        payload["max_tokens"] = max_tok
    pres = _coerce_float(
        sampling.get("presencePenalty")
        if "presencePenalty" in sampling
        else sampling.get("presence_penalty")
    )
    if pres is not None:
        payload["presence_penalty"] = pres
    freq = _coerce_float(
        sampling.get("frequencyPenalty")
        if "frequencyPenalty" in sampling
        else sampling.get("frequency_penalty")
    )
    if freq is not None:
        payload["frequency_penalty"] = freq

    e = (effort or "").strip().lower()
    if e and e != "off":
        payload["reasoning_effort"] = e
    return payload


def _normalize_openai_tool_calls(raw_tool_calls: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_tool_calls, list):
        return []
    normalized: list[dict[str, Any]] = []
    for item in raw_tool_calls:
        if not isinstance(item, dict):
            continue
        entry = dict(item)
        fn = entry.get("function")
        if isinstance(fn, dict):
            entry["function"] = dict(fn)
        normalized.append(entry)
    return normalized


def parse_openai_response_with_tools(
    data: dict[str, Any],
) -> tuple[str, str, list[dict[str, Any]]]:
    """Extract (text, thought, tool_calls) from OpenAI Chat Completions response."""
    if not isinstance(data, dict):
        raise DirectRpApiError("OpenAI 接口返回了无效的响应格式。", category=ErrorCategory.UNKNOWN)

    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        err = data.get("error")
        if isinstance(err, dict) and err.get("message"):
            raise DirectRpApiError(f"上游返回错误：{err.get('message')}")
        raise DirectRpApiError("OpenAI 接口未返回 choices。")

    choice = choices[0] if isinstance(choices[0], dict) else {}
    msg = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    raw_content = msg.get("content")
    thought_parts: list[str] = []
    text_parts: list[str] = []

    for key in ("reasoning_content", "reasoning"):
        rval = msg.get(key)
        if isinstance(rval, str) and rval.strip():
            thought_parts.append(rval.strip())

    if isinstance(raw_content, str):
        text_parts.append(raw_content)
    elif isinstance(raw_content, list):
        for item in raw_content:
            if isinstance(item, str):
                text_parts.append(item)
            elif isinstance(item, dict):
                itype = str(item.get("type") or "").lower()
                text_val = item.get("text")
                if not isinstance(text_val, str):
                    continue
                if itype in ("thinking", "reasoning"):
                    thought_parts.append(text_val)
                else:
                    text_parts.append(text_val)

    tool_calls = _normalize_openai_tool_calls(msg.get("tool_calls"))
    reply_text = "".join(text_parts).strip()
    thought_text = "\n".join(thought_parts).strip()
    if not reply_text and not tool_calls:
        finish_reason = str(choice.get("finish_reason") or "").strip()
        if finish_reason:
            raise DirectRpApiError(f"接口未返回有效正文（finish_reason={finish_reason}）。")
        raise DirectRpApiError("接口返回了空回复。")
    return reply_text, thought_text, tool_calls


def parse_openai_response(
    data: dict[str, Any],
    *,
    include_tool_calls: bool = False,
) -> tuple[str, str] | tuple[str, str, list[dict[str, Any]]]:
    """Extract (text, thought) or (text, thought, tool_calls) from OpenAI response."""
    reply_text, thought_text, tool_calls = parse_openai_response_with_tools(data)
    if include_tool_calls:
        return reply_text, thought_text, tool_calls
    return reply_text, thought_text


def _parse_retry_after(headers: httpx.Headers) -> float | None:
    raw = headers.get("retry-after")
    if not raw:
        return None
    try:
        secs = float(raw.strip())
    except ValueError:
        return None
    if secs < 0:
        return None
    return min(secs, _MAX_RETRY_AFTER_S)


def _extract_error_detail(resp: httpx.Response, secret: str) -> str:
    detail = ""
    try:
        body = resp.json()
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict):
                detail = str(err.get("message") or err.get("status") or "")
            elif isinstance(err, str):
                detail = err
            elif isinstance(body.get("message"), str):
                detail = body["message"]
    except ValueError:
        detail = (resp.text or "")[:240]
    detail = re.sub(r"\s+", " ", detail).strip()[:240]
    return redact_secrets(detail, (secret,))


def _classify_http_error(
    status_code: int, detail: str, provider: str
) -> DirectRpApiError:
    suffix = f"：{detail}" if detail else ""
    if status_code == 400:
        return DirectRpApiError(
            f"请求参数被拒绝（HTTP 400）{suffix}",
            status=RunStatus.ERROR,
            category=ErrorCategory.INVALID_ARGUMENT,
            http_status=400,
        )
    if status_code == 401:
        return DirectRpApiError(
            f"API Key 鉴权失败（HTTP 401），请检查 `/rp api key`{suffix}",
            status=RunStatus.ERROR,
            category=ErrorCategory.AUTH,
            http_status=401,
        )
    if status_code == 403:
        return DirectRpApiError(
            f"无权限访问该模型或接口（HTTP 403）{suffix}",
            status=RunStatus.ERROR,
            category=ErrorCategory.PERMISSION,
            http_status=403,
        )
    if status_code == 404:
        return DirectRpApiError(
            f"接口地址或模型不存在（HTTP 404），请检查 `/rp api url` 与 `/rp model`{suffix}",
            status=RunStatus.ERROR,
            category=ErrorCategory.NOT_FOUND,
            http_status=404,
        )
    if status_code == 429:
        return DirectRpApiError(
            f"{provider} 触发限流或配额不足（HTTP 429）{suffix}",
            status=RunStatus.THROTTLE,
            category=ErrorCategory.RATE_LIMIT,
            http_status=429,
        )
    return DirectRpApiError(
        f"上游接口返回异常（HTTP {status_code}）{suffix}",
        status=RunStatus.ERROR,
        category=ErrorCategory.NETWORK,
        http_status=status_code,
    )


async def _post_json_with_retry(
    url: str,
    *,
    headers: dict[str, str],
    payload: dict[str, Any],
    provider: str,
    secret: str,
    timeout: httpx.Timeout = _HTTP_TIMEOUT,
    max_retries: int = _MAX_RETRIES,
) -> dict[str, Any]:
    """POST JSON with bounded exponential backoff on network errors and 429/502/503/504."""
    async with httpx.AsyncClient(timeout=timeout, trust_env=not _is_loopback_url(url)) as client:
        for attempt in range(max_retries + 1):
            try:
                resp = await client.post(url, headers=headers, json=payload)
            except httpx.TimeoutException as exc:
                safe_err = redact_secrets(f"{exc.__class__.__name__}: {exc}", (secret,))
                if attempt < max_retries:
                    delay = _RETRY_BASE_DELAY_S * (2 ** attempt)
                    logger.warning(
                        "rp_direct %s timeout attempt=%d/%d retry=%.1fs err=%s",
                        provider, attempt + 1, max_retries + 1, delay, safe_err,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise DirectRpApiError(
                    f"直连 {provider} 请求超时，请稍后重试。",
                    status=RunStatus.TIMEOUT,
                    category=ErrorCategory.TIMEOUT,
                ) from exc
            except (httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                safe_err = redact_secrets(f"{exc.__class__.__name__}: {exc}", (secret,))
                if attempt < max_retries:
                    delay = _RETRY_BASE_DELAY_S * (2 ** attempt)
                    logger.warning(
                        "rp_direct %s network_error attempt=%d/%d retry=%.1fs err=%s",
                        provider, attempt + 1, max_retries + 1, delay, safe_err,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise DirectRpApiError(
                    f"无法连接 {provider} 接口（网络异常：{safe_err}）。",
                    status=RunStatus.ERROR,
                    category=ErrorCategory.NETWORK,
                ) from exc

            if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < max_retries:
                retry_after = _parse_retry_after(resp.headers)
                delay = retry_after if retry_after is not None else (_RETRY_BASE_DELAY_S * (2 ** attempt))
                logger.warning(
                    "rp_direct %s http=%d attempt=%d/%d retry=%.1fs",
                    provider, resp.status_code, attempt + 1, max_retries + 1, delay,
                )
                await asyncio.sleep(delay)
                continue

            if 300 <= resp.status_code < 400:
                loc = redact_secrets(resp.headers.get("location", ""), (secret,))
                hint = f"（目标：{loc}）" if loc else ""
                raise DirectRpApiError(
                    f"接口发生重定向（HTTP {resp.status_code}）{hint}，请检查 `/rp api url` 是否应改用 `https://` 或最终地址。",
                    status=RunStatus.ERROR,
                    category=ErrorCategory.NETWORK,
                    http_status=resp.status_code,
                )

            if resp.status_code >= 400:
                detail = _extract_error_detail(resp, secret)
                raise _classify_http_error(resp.status_code, detail, provider)

            try:
                data = resp.json()
            except ValueError as exc:
                raise DirectRpApiError(
                    f"{provider} 返回了非 JSON 响应（HTTP {resp.status_code}）。",
                    status=RunStatus.ERROR,
                    category=ErrorCategory.UNKNOWN,
                    http_status=resp.status_code,
                ) from exc
            if not isinstance(data, dict):
                raise DirectRpApiError(
                    f"{provider} 返回了无效的 JSON 结构。",
                    status=RunStatus.ERROR,
                    category=ErrorCategory.UNKNOWN,
                )
            return data

    raise DirectRpApiError(f"直连 {provider} 请求失败。")


def _select_openai_400_drop_field(
    exc: DirectRpApiError,
    payload: dict[str, Any],
) -> str | None:
    if exc.http_status != 400:
        return None
    msg_low = (exc.message or "").lower()
    if "toolConfig" in payload and ("toolconfig" in msg_low or "tool_config" in msg_low):
        return "toolConfig"
    if "reasoning_effort" in payload and ("reasoning_effort" in msg_low or "reasoning" in msg_low):
        return "reasoning_effort"
    if any(tok in msg_low for tok in _GENERIC_UNSUPPORTED_FIELD_TOKENS):
        if "toolConfig" in payload:
            return "toolConfig"
        if "reasoning_effort" in payload:
            return "reasoning_effort"
    return None


async def call_direct_llm(
    cfg: ResolvedRpApiConfig,
    messages: list[dict[str, Any]],
    *,
    sampling: dict[str, Any] | None = None,
    request_payload: dict[str, Any] | None = None,
    include_tool_calls: bool = False,
    timeout: httpx.Timeout = _HTTP_TIMEOUT,
    max_retries: int = _MAX_RETRIES,
) -> tuple[str, str] | tuple[str, str, list[dict[str, Any]]]:
    """Call Gemini official REST or OpenAI-compatible Chat Completions."""
    if cfg.provider == "gemini":
        endpoint = build_gemini_endpoint(cfg.base_url, cfg.model)
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": cfg.api_key,
        }
        payload = build_gemini_payload(
            messages,
            model=cfg.model,
            effort=cfg.effort,
            sampling=sampling,
        )
        data = await _post_json_with_retry(
            endpoint,
            headers=headers,
            payload=payload,
            provider="gemini",
            secret=cfg.api_key,
            timeout=timeout,
            max_retries=max_retries,
        )
        reply_text, thought_text = parse_gemini_response(data)
        if include_tool_calls:
            return reply_text, thought_text, []
        return reply_text, thought_text

    if cfg.provider == "openai":
        endpoint = normalize_openai_completions_url(cfg.base_url)
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {cfg.api_key}",
        }
        cur_payload = build_openai_payload(
            messages,
            model=cfg.model,
            effort=cfg.effort,
            sampling=sampling,
            request_payload=request_payload,
        )
        dropped: set[str] = set()
        while True:
            try:
                data = await _post_json_with_retry(
                    endpoint,
                    headers=headers,
                    payload=cur_payload,
                    provider="openai",
                    secret=cfg.api_key,
                    timeout=timeout,
                    max_retries=max_retries,
                )
                break
            except DirectRpApiError as exc:
                drop_field = _select_openai_400_drop_field(exc, cur_payload)
                if drop_field and drop_field not in dropped:
                    logger.warning(
                        "rp_direct openai 400 on %s; retrying once without it",
                        drop_field,
                    )
                    dropped.add(drop_field)
                    cur_payload = dict(cur_payload)
                    cur_payload.pop(drop_field, None)
                    continue
                raise
        return parse_openai_response(data, include_tool_calls=include_tool_calls)

    raise DirectRpApiError(f"不支持的直连引擎：{cfg.provider}")


async def run_direct_rp_turn(
    prompt: str,
    session_dir: str,
    *,
    call_tavern_fn,
    no_active_card_text_fn=None,
) -> RunResult:
    """Execute one direct RP turn: assemble -> HTTP LLM -> commit -> render bubbles."""
    started = time.monotonic()
    cfg = resolve_rp_api_config()
    backend_tag = f"rp-{cfg.provider}"

    config_err = _validate_resolved_config(cfg)
    if config_err:
        return RunResult(
            text=format_error("RP 直连未就绪", config_err),
            status=RunStatus.ERROR,
            error_category=ErrorCategory.ENV_INIT,
            backend=backend_tag,
            model=cfg.model,
        )

    assembled = await call_tavern_fn(
        "assemble-direct-messages",
        session_dir=session_dir,
        stdin_payload={"userInput": prompt, "model": cfg.model},
    )
    if not assembled.get("ok"):
        if assembled.get("code") == "NO_ACTIVE_CARD":
            card_hint = (
                no_active_card_text_fn()
                if callable(no_active_card_text_fn)
                else format_info("尚未选择角色卡", "请先使用 `/cards` 或 `/card` 选择角色卡。")
            )
            return RunResult(
                text=card_hint,
                status=RunStatus.OK,
                backend=backend_tag,
                model=cfg.model,
            )
        msg = redact_secrets(
            str(assembled.get("message") or "酒馆组装上下文失败，请检查角色卡与插件配置。"),
            (cfg.api_key,),
        )
        return RunResult(
            text=format_error("酒馆 RP 组装失败", msg),
            status=RunStatus.ERROR,
            error_category=ErrorCategory.ENV_INIT,
            backend=backend_tag,
            model=cfg.model,
        )

    raw_req_payload = assembled.get("requestPayload")
    request_payload = (
        raw_req_payload
        if isinstance(raw_req_payload, dict) and raw_req_payload
        else None
    )

    messages = assembled.get("messages")
    if not isinstance(messages, list) or not messages:
        rp_msgs = request_payload.get("messages") if isinstance(request_payload, dict) else None
        if isinstance(rp_msgs, list) and rp_msgs:
            messages = rp_msgs
        else:
            return RunResult(
                text=format_error("酒馆 RP 组装失败", "未生成有效的对话上下文。"),
                status=RunStatus.ERROR,
                error_category=ErrorCategory.ENV_INIT,
                backend=backend_tag,
                model=cfg.model,
            )

    story_key = str(assembled.get("storyKey") or "")
    resolved_user_input = str(assembled.get("resolvedUserInput") or prompt)
    prefill_text = str(assembled.get("prefillText") or "")
    sampling = assembled.get("sampling")
    if not isinstance(sampling, dict):
        sampling = assembled.get("samplingMeta") if isinstance(assembled.get("samplingMeta"), dict) else {}

    try:
        llm_result = await call_direct_llm(
            cfg,
            messages,
            sampling=sampling,
            request_payload=request_payload if cfg.provider == "openai" else None,
            include_tool_calls=True,
        )
        if isinstance(llm_result, tuple) and len(llm_result) >= 3:
            raw_reply, thought, tool_calls = llm_result[0], llm_result[1], llm_result[2]
        else:
            raw_reply, thought = llm_result[0], llm_result[1]
            tool_calls = []
        if not isinstance(tool_calls, list):
            tool_calls = []
    except DirectRpApiError as exc:
        safe_msg = redact_secrets(exc.message, (cfg.api_key,))
        return RunResult(
            text=format_error(f"RP 直连失败（{cfg.provider}）", safe_msg),
            status=exc.status,
            error_category=exc.category,
            backend=backend_tag,
            raw_error=safe_msg,
            model=cfg.model,
            elapsed_s=time.monotonic() - started,
        )
    except Exception as exc:
        safe_msg = redact_secrets(f"{exc.__class__.__name__}: {exc}", (cfg.api_key,))
        logger.warning("rp_direct unexpected error provider=%s: %s", cfg.provider, safe_msg)
        return RunResult(
            text=format_error(f"RP 直连异常（{cfg.provider}）", safe_msg),
            status=RunStatus.ERROR,
            error_category=ErrorCategory.UNKNOWN,
            backend=backend_tag,
            raw_error=safe_msg,
            model=cfg.model,
            elapsed_s=time.monotonic() - started,
        )

    commit_payload: dict[str, Any] = {
        "storyKey": story_key,
        "userInput": resolved_user_input,
        "rawReply": raw_reply,
        "thought": thought,
        "toolCalls": tool_calls,
        "prefillText": "" if cfg.provider == "gemini" else prefill_text,
    }
    raw_expected_card_id = assembled.get("expectedCardId")
    if isinstance(raw_expected_card_id, str) and raw_expected_card_id.strip():
        commit_payload["expectedCardId"] = raw_expected_card_id.strip()
    raw_expected_turn_count = assembled.get("expectedTurnCount")
    if isinstance(raw_expected_turn_count, int) and not isinstance(raw_expected_turn_count, bool):
        commit_payload["expectedTurnCount"] = raw_expected_turn_count

    committed = await call_tavern_fn(
        "commit-direct-turn",
        session_dir=session_dir,
        stdin_payload=commit_payload,
    )

    elapsed_s = time.monotonic() - started
    if committed.get("ok"):
        raw_msgs = committed.get("formattedMessages")
        if isinstance(raw_msgs, list):
            bubbles = [
                _strip_file_links(m).strip()
                for m in raw_msgs
                if isinstance(m, str) and m.strip()
            ]
            bubbles = [b for b in bubbles if b]
            if bubbles:
                return RunResult(
                    text=bubbles[0],
                    extra_texts=tuple(bubbles[1:]),
                    status=RunStatus.OK,
                    backend=backend_tag,
                    model=cfg.model,
                    elapsed_s=elapsed_s,
                )
        formatted_text = committed.get("formattedText")
        if isinstance(formatted_text, str) and formatted_text.strip():
            return RunResult(
                text=_strip_file_links(formatted_text).strip(),
                status=RunStatus.OK,
                backend=backend_tag,
                model=cfg.model,
                elapsed_s=elapsed_s,
            )

    commit_code = str(committed.get("code") or "")
    commit_msg = redact_secrets(
        str(committed.get("message") or ""),
        (cfg.api_key,),
    )
    logger.warning(
        "rp_direct commit-direct-turn failed provider=%s code=%s",
        cfg.provider, commit_code,
    )
    if commit_code == "STALE_TURN":
        return RunResult(
            text=format_info(
                "本轮已取消写入",
                commit_msg or "本轮生成期间角色卡、存档或 RP 状态已变更，已放弃写入，请重新发送。",
            ),
            status=RunStatus.OK,
            backend=backend_tag,
            model=cfg.model,
            elapsed_s=elapsed_s,
        )
    return RunResult(
        text=format_error(
            "酒馆 RP 落盘失败",
            commit_msg or "剧情落盘未完成，为避免状态错乱已中止发送，请重试。",
        ),
        status=RunStatus.ERROR,
        error_category=ErrorCategory.ENV_INIT,
        backend=backend_tag,
        raw_error=commit_msg or commit_code,
        model=cfg.model,
        elapsed_s=elapsed_s,
    )


async def test_direct_rp_connection() -> str:
    """Run a minimal connectivity probe for `/rp api test`."""

    cfg = resolve_rp_api_config()
    config_err = _validate_resolved_config(cfg)
    if config_err:
        return format_error("RP 直连测试失败", config_err)

    started = time.monotonic()
    try:
        reply_text, _ = await call_direct_llm(
            cfg,
            [{"role": "user", "content": "Reply with OK."}],
            sampling={"maxTokens": 1024, "temperature": 0.0},
            timeout=_TEST_TIMEOUT,
            max_retries=0,
        )
    except DirectRpApiError as exc:
        safe_msg = redact_secrets(exc.message, (cfg.api_key,))
        return format_error(
            "RP 直连测试失败",
            f"- 引擎：`{cfg.provider}`\n- 模型：`{cfg.model}`\n- 原因：{safe_msg}",
        )
    except Exception as exc:
        safe_msg = redact_secrets(f"{exc.__class__.__name__}: {exc}", (cfg.api_key,))
        return format_error(
            "RP 直连测试失败",
            f"- 引擎：`{cfg.provider}`\n- 模型：`{cfg.model}`\n- 原因：{safe_msg}",
        )

    elapsed_ms = int((time.monotonic() - started) * 1000)
    preview = redact_secrets(re.sub(r"\s+", " ", reply_text).strip()[:60], (cfg.api_key,))
    endpoint_display = (
        build_gemini_endpoint(cfg.base_url, cfg.model)
        if cfg.provider == "gemini"
        else normalize_openai_completions_url(cfg.base_url)
    )
    detail = (
        f"- 引擎：`{cfg.provider}`\n"
        f"- 模型：`{cfg.model}`\n"
        f"- 端点：`{endpoint_display}`\n"
        f"- 延迟：`{elapsed_ms} ms`\n"
        f"- 返回：`{preview or 'OK'}`"
    )
    return format_error("RP 直连测试通过", detail, emoji="🟢", quote_detail=False)
