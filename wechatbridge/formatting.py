"""L3 display formatting: ANSI/HTML cleaning, style-B cards, CLI error
classification and ``RunResult`` builders, message chunking, file-link
stripping and the display-only bridge-card predicates.

``_KNOWN_BRIDGE_BUBBLE_TITLES`` / ``is_bridge_formatted_reply`` and friends
are DISPLAY-ONLY helpers; production control flow must use ``RunStatus``.
"""

from __future__ import annotations

import os
import re
from urllib.parse import unquote

from .config import config
from .result import ErrorCategory, RunResult, RunStatus, status_for_category
from .security import _redact_live_key

import logging
logger = logging.getLogger("wechatbridge.runner.formatting")


ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")


HTML_TAG_RE = re.compile(
    r"</?(?:b|i|em|strong|code|pre|a|br|div|span|p|u|s|ul|ol|li|table|thead|tbody|tr|td|th|h[1-6]|blockquote|font|center|hr)(?:\s[^<>]*)?/?>",
    re.IGNORECASE,
)


_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")


_ASCII_CJK_TAIL_RE = re.compile(r"[a-zA-Z0-9._~%+=:-]([\u4e00-\u9fff]+)$")


_CJK_TAIL_RE = re.compile(r"[\u4e00-\u9fff]+$")


_PAYLOAD_SIZE_RE = re.compile(
    r"request\s+payload\s+size\s+exceeds\s+the\s+limit"
    r"|payload\s+too\s+large"
    r"|request\s+entity\s+too\s+large"
    r"|content[-\s]?length\s+(?:exceeds|exceeded|is\s+too\s+large)"
    # agy 1.5.31 inline-media budget: the two real stderr wordings. The cap
    # group deliberately requires a filled-in number, so Go template strings
    # like "(cap %d)" never match.
    r"|request\s+inline\s+media\s+budget\s+exceeded"
    r"|exceeds\s+remaining\s+inline\s+media\s+budget\s*\(\s*cap\s*\d+",
    re.IGNORECASE,
)


_HTTP_413_RE = re.compile(r"(?:status|code|http)\s*[:=]?\s*413\b")


_JSON_413_RE = re.compile(r'"code"\s*:\s*413')


_CONTEXT_TOKEN_RE = re.compile(
    r"input\s+token\s+count\s+exceeds\s+the\s+maximum"
    r"|context\s+length\s+exceeded"
    r"|maximum\s+context\s+length"
    r"|context\s+window\s+exceeded"
    r"|too\s+many\s+tokens"
    r"|your\s+input\s+context\s+is\s+too\s+long",
    re.IGNORECASE,
)


_ISAE_RE = re.compile(r"invalid_argument|resource_exhausted", re.IGNORECASE)


_CTX_KW_RE = re.compile(r"context|token|maximum", re.IGNORECASE)


_WORD_401_RE = re.compile(r"\b401\b")


_WORD_429_RE = re.compile(r"\b429\b")


_HTTP_429_RE = re.compile(r"(?:status|code|http)\s*[:=]?\s*429\b")


_STALLED_RE = re.compile(r"\bstalled for \d+\s*s")


_HTTP_5XX_NET_RE = re.compile(r"(?:status|code|http)\s*[:=]?\s*(?:502|503|522)\b")


_HTTP_5XX_TIMEOUT_RE = re.compile(r"(?:status|code|http)\s*[:=]?\s*(?:504|524)\b")


_THIRD_PARTY_QUOTA_RE = re.compile(r"third[-\s]?party\s+quota", re.IGNORECASE)


_RESETS_IN_RE = re.compile(r"\bresets\s+in\s+(\d+[dhms](?:\d+[dhms])*)", re.IGNORECASE)


_RESET_PART_RE = re.compile(r"(\d+)([dhms])")


_MD_FILE_LINK_EXTRACT_RE = re.compile(
    r"\[((?:[^\[\]]|\[[^\[\]]*\])+)\]\((?:file:///|/|\.\.?/)(?:[^()\s]|\([^()\s]*\))+\)"
)


_FILE_URI_LINK_STRIP_RE = re.compile(
    r"\[([^\[\]]+)\]\(file:///[^)]+\)"
)


_FILE_URI_LINK_STRIP_FALLBACK_RE = re.compile(
    r"\[([^\[\]]+)\]\((?:file:///|/|\.\.?/)[^)]+\)"
)


def clean_output(text: str) -> str:
    """Remove ANSI escape codes and HTML tags from CLI output."""
    text = ANSI_RE.sub("", text)
    text = HTML_TAG_RE.sub("", text)
    text = _MULTI_NEWLINE_RE.sub("\n\n", text)
    return text.strip()


EMPTY_REPLY = (
    "🟡 **未收到助手回复**\n"
    "> 后端未返回内容，可能是额度耗尽或连接中断。\n"
    "> 请稍后重试，或发送 `/new` 开启新对话。"
)


RETRYABLE_THROTTLE_TITLES = (
    "助手通道繁忙",
    "请求较多",
)


QUOTA_TITLES = (
    "额度相关",
    "额度已用尽",
    "当前模型额度已用尽",
    "当前账号额度已用尽",
)


THROTTLE_TITLES = RETRYABLE_THROTTLE_TITLES + QUOTA_TITLES


_BRIDGE_BUBBLE_HEADER_RE = re.compile(
    r"^(?P<mark>[🔴🟡])\s+\*\*(?P<title>[^*]+?)\*\*(?:\s+·\s+.*)?$"
)


_KNOWN_BRIDGE_BUBBLE_TITLES: frozenset[str] = frozenset({
    # format_cli_error categories
    "未登录", "账号需要验证", "请求内容过大", "会话内容过长",
    "请求参数无效", "当前模型额度已用尽", "当前账号额度已用尽",
    "额度已用尽", "额度相关", "助手通道繁忙",
    "请求较多", "网络错误", "助手连接中断", "模型响应超时",
    "权限不足", "超时", "会话不存在", "模型无效", "助手不可用",
    "未找到", "执行失败", "模型不可用",
    # format_timeout_error / format_upstream_retry_notice
    "处理超时", "上游繁忙，正在重试",
    # EMPTY_REPLY
    "未收到助手回复",
    # format_oversized_artifact_notice / format_artifact_send_failure_notice
    "文件过大", "文件未能发送",
    # main.py / 5 backends: format_error / format_notice / format_warn titles
    "危险操作确认", "危险", "提醒", "上游冷却中",  # incl. test titles
    "缺少依赖", "缺少参数", "工作区异常", "消息处理失败",
    "未授权用户", "图片处理失败", "文件处理失败", "视频处理失败", "没听清语音",
    "暂不支持该消息类型", "当前后端不支持视频理解", "上下文安全提示", "当前助手引擎",
    "当前状态", "当前模型", "当前工作目录", "目录不允许",
    "微信端不支持", "该功能已禁用", "该指令在微信端禁用",
    "该指令当前不支持 dsh 引擎", "查询超时",
    "工作目录数量已达上限 (16)", "附加目录数量已达上限 (16)",
    "写入人格文档失败", "读取人格文档失败", "清除人格文档失败",
    "重置人格文档失败", "人格已重置", "人格已重置为全局默认",
    "人格文档不存在", "人格文档已更新", "人格文档已清除",
    "全局默认人格文档不存在", "本就无人格文档",
    "无法获取模型列表", "模型不存在",
    "已停止当前任务", "已取消", "对话已重置",
    "失败", "面板",  # generic titles used in format_* smoke tests
    "会话初始化失败", "发现新版本", "执行出错", "文件太大了",
    "未知引擎", "消息过长", "空的消息",
    "已添加工作目录", "已记录工作目录", "已清空工作目录",
    "当前没有可清空的对话", "当前没有正在执行的任务",
    "助手说明", "扩展工具说明", "版本信息",
    "wechatbridge 支持指令 (agy)", "wechatbridge 支持指令 (codex)",
    "wechatbridge 支持指令 (dsh)", "wechatbridge 支持指令 (grok)",
    "wechatbridge 支持指令 (pig)",
    "codex 可用模型", "codex 可用模型（参考）", "codex 的 agents",
    "可用模型 (pig)", "/add-dir 用法", "/persona 用法",
    # v1.18.0 persistent-memory slash cards
    "清空持久记忆确认", "用法错误", "记忆操作失败",
    "持久记忆未启用", "持久记忆已清空", "已取消待确认的危险操作",
    "自动召回状态", "最近一次召回", "持久记忆统计",
    "自动召回已开启", "自动召回已关闭", "记忆删除完成",
})


def _quote_detail(detail: str) -> str:
    """Render *detail* as a Markdown quote block (one `> ` prefix per line).

    Blank lines become a bare `>` so quoting survives round-trips. Fence lines
    and their interior code are emitted verbatim (no `> ` prefix) so triple-
    backtick code blocks are not broken by quoting. Only the trailing newline
    is stripped; interior line structure is preserved.
    """
    lines = (detail or "").rstrip("\n").split("\n")
    out: list[str] = []
    in_fence = False
    for ln in lines:
        stripped = ln.lstrip()
        if stripped.startswith("```"):
            # Fence markers (open and close) and nothing else inside a quote.
            in_fence = not in_fence
            out.append(ln)
        elif in_fence:
            out.append(ln)
        else:
            out.append(("> " + ln) if ln else ">")
    return "\n".join(out)


def format_error(
    title: str,
    detail: str = "",
    *,
    emoji: str = "🔴",
    quote_detail: bool = True,
) -> str:
    """Style-B error card: `🔴 **title**` followed by a quoted detail block.

    No `#`/`##` headings and no double-wrapped emoji. ``quote_detail=False``
    keeps the detail as plain Markdown (used when it contains code fences).
    ``emoji`` is overridable for callers that need a different colour dot.
    """
    mark = (emoji or "🔴").strip() or "🔴"
    title = (title or "错误").strip().replace("\n", " ")
    detail = (detail or "").strip()
    if not detail:
        return f"{mark} **{title}**"
    body = _quote_detail(detail) if quote_detail else detail
    return f"{mark} **{title}**\n{body}"


def format_notice(title: str, detail: str = "", *, quote_detail: bool = True) -> str:
    """Style-B notice card with 🟡 (throttle / quota / retry / reminders)."""
    return format_error(title, detail, emoji="🟡", quote_detail=quote_detail)


def format_warn(title: str, detail: str = "", *, quote_detail: bool = True) -> str:
    """Style-B warning card with 🟡 (warning / oversized / failed / danger)."""
    return format_error(title, detail, emoji="🟡", quote_detail=quote_detail)


def format_ok(
    title: str,
    detail: str = "",
    *,
    inline: bool = False,
) -> str:
    """Style-B success card with 🟢.

    ``inline=True`` with a short single-line detail yields a compact one-line
    card (`🟢 **title** · detail`); otherwise a standard quoted card.
    """
    mark = "🟢"
    title = (title or "完成").strip().replace("\n", " ")
    detail = (detail or "").strip()
    if inline and detail and "\n" not in detail:
        return f"{mark} **{title}** · {detail}"
    return format_error(title, detail, emoji=mark)


def format_info(
    title: str,
    detail: str = "",
    *,
    quote_detail: bool = False,
) -> str:
    """Style-B info card with ⚪ (info panels: /help, /status, /version, …).

    Detail keeps its original Markdown (lists / code fences) by default.
    """
    return format_error(title, detail, emoji="⚪", quote_detail=quote_detail)


def format_switch_ok(title: str, backend: str, model: str) -> str:
    """Compact one-line success card for mode/model/backend switches.

    Carries the current engine and model label so the user can confirm the
    active context without a second ``/status`` call.
    """
    backend = (backend or "?").strip() or "?"
    model = (model or "默认").strip() or "默认"
    return format_ok(title, f"当前 `{backend}` / `{model}`", inline=True)


def is_bridge_formatted_reply(text: str) -> bool:
    """True if *text* is already a style-B formatted card.

    Used so backends never re-run format_cli_error on an already-formatted
    display (which would wash a 🟡 throttle copy into a generic 🔴 failure),
    and so zero-exit structured errors count as failed (no mark_initialized).
    """
    if not text or not isinstance(text, str):
        return False
    header = text.lstrip().split("\n", 1)[0].strip()
    match = _BRIDGE_BUBBLE_HEADER_RE.match(header)
    if not match:
        return False
    return match.group("title").strip() in _KNOWN_BRIDGE_BUBBLE_TITLES


def format_oversized_artifact_notice(art_name: str, size_mb: float) -> str:
    """User-facing text when an artifact is too large to send back to WeChat.

    Must never include server absolute paths — only the display name and size.
    """
    name = (art_name or "file").replace("`", "'").strip() or "file"
    return format_warn(
        "文件过大",
        f"`{name}` {float(size_mb):.1f} MB\n"
        "文件已生成，但太大无法发到微信。请到服务器目录获取，或让我改小后再试。",
    )


_ARTIFACT_FAIL_REASONS = {
    "skipped": "不在允许回传的目录内，已跳过",
    "not_found": "文件不存在或不是普通文件",
    "send_failed": "发送失败，请稍后重试",
    "error": "发送出错，请稍后重试",
}


def format_artifact_send_failure_notice(art_name: str, reason: str) -> str:
    """User-facing text when an artifact cannot be sent back to WeChat.

    ``reason`` is an internal code: skipped / not_found / send_failed / error.
    Must never include server absolute paths — only the display name and
    reason. The display name is redacted through :func:`_redact_live_key`
    so a live key embedded in the artifact filename can never ride the
    notice back to the user.
    """
    name = _redact_live_key((art_name or "file").replace("`", "'").strip()) or "file"
    detail = _ARTIFACT_FAIL_REASONS.get(reason) or _ARTIFACT_FAIL_REASONS["error"]
    return format_warn("文件未能发送", f"`{name}`\n{detail}")


_RESET_PART_MAX_DIGITS = 6


_RESET_UNIT_SECONDS = {"d": 86400, "h": 3600, "m": 60, "s": 1}


def _extract_reset_seconds(raw: str) -> int:
    """Total seconds of the first ``Resets in ...`` hint in *raw*, or 0.

    Parses the matched duration case-insensitively. Each numeric segment is
    clamped to at most 6 significant digits so a pathological 4300-digit
    number cannot raise ``ValueError`` in ``int()``. Returns 0 when no hint
    is present or the computed total is non-positive.
    """
    match = _RESETS_IN_RE.search(raw or "")
    if not match:
        return 0
    total = 0
    for num, unit in _RESET_PART_RE.findall(match.group(1).lower()):
        digits = num.lstrip("0")[:_RESET_PART_MAX_DIGITS] or "0"
        total += int(digits) * _RESET_UNIT_SECONDS.get(unit, 0)
    return total if total > 0 else 0


def _extract_reset_hint_cn(raw: str) -> str:
    """Parse an upstream ``Resets in 142h4m22s`` hint into safe Chinese.

    Accepts ``d``/``h``/``m``/``s`` components in any order (e.g. ``2d3h``,
    ``45m10s``, ``30s``). Durations >= 24h are folded into days + hours;
    shorter ones into hours + minutes, or just minutes. Returns an empty
    string when no hint is present or its total is non-positive. The raw
    English is never echoed.
    """
    total_seconds = _extract_reset_seconds(raw)
    if total_seconds <= 0:
        return ""
    total_minutes = total_seconds // 60
    # Sub-minute durations still deserve an approximate lower bound.
    if total_minutes == 0:
        return "约 1 分钟后重置"
    days, rem = divmod(total_minutes, 24 * 60)
    hours, minutes = divmod(rem, 60)
    if days:
        return f"约 {days} 天 {hours} 小时后重置"
    if hours:
        return f"约 {hours} 小时 {minutes} 分钟后重置"
    return f"约 {minutes} 分钟后重置"


def _classify_cli_error(raw_message: str, *, backend: str = "") -> ErrorCategory:
    """Classify a backend error string into an :class:`ErrorCategory`.

    ``ErrorCategory`` inherits ``str``, so all historical callers comparing
    the result to a plain label (``== "auth"``) keep working unchanged.
    This is a pure function (no I/O, no logging).
    """
    raw = clean_output(raw_message or "") or ""
    lower = raw.lower()
    backend = (backend or "").strip().lower()

    # --- 1. Payload / request body too large (413) --------------------------------
    # Match explicit payload/body-size phrases first to avoid
    # catching a bare 413 that appears in dates or path segments.
    if _PAYLOAD_SIZE_RE.search(lower):
        return ErrorCategory.PAYLOAD_TOO_LARGE
    # HTTP 413 with surrounding context (status/code/http prefix or JSON \"code\":413)
    if _HTTP_413_RE.search(lower) or _JSON_413_RE.search(lower):
        return ErrorCategory.PAYLOAD_TOO_LARGE

    # --- 2. Context / token limit -------------------------------------------------
    if _CONTEXT_TOKEN_RE.search(lower):
        return ErrorCategory.CONTEXT_TOO_LARGE
    # INVALID_ARGUMENT or RESOURCE_EXHAUSTED combined with context/token max signals
    if _ISAE_RE.search(lower) and _CTX_KW_RE.search(lower):
        return ErrorCategory.CONTEXT_TOO_LARGE

    # --- 3. Generic INVALID_ARGUMENT (not payload/context) ------------------------
    if "invalid_argument" in lower:
        return ErrorCategory.INVALID_ARGUMENT

    # --- 4. Auth / login ----------------------------------------------------------
    if backend == "codex":
        if (
            "codex login" in lower
            or "codex_api_key" in lower
            or "codex api key" in lower
            or "codex api-key" in lower
            or "authentication required" in lower
            or "not authenticated" in lower
            or "not logged in" in lower
            or "logged out" in lower
            or "login required" in lower
            or "log in to continue" in lower
            or "login to continue" in lower
            or "must be logged in" in lower
            or "you must be logged in" in lower
            or "no valid credentials" in lower
            or "missing credentials" in lower
            or "invalid credentials" in lower
            or "credentials required" in lower
            or "please log in" in lower
            or "please login" in lower
            or "unauthorized" in lower
            or "401" in lower and ("auth" in lower or "token" in lower or "login" in lower)
        ):
            return ErrorCategory.AUTH

    if backend == "pig":
        if (
            "no api key found" in lower
            or "invalid api key" in lower
            or "incorrect api key" in lower
            or (
                "failed to resolve" in lower
                and ("api key" in lower or "api_key" in lower or "apikey" in lower)
            )
            or _WORD_401_RE.search(lower)
        ):
            return ErrorCategory.AUTH

    if (
        "not signed in" in lower
        or "authenticate" in lower
        or "login --device" in lower
        or "grok login" in lower
        or "please log in" in lower
        or "please login" in lower
        or "not authenticated" in lower
        or "unauthorized" in lower
        or "401" in lower and ("auth" in lower or "token" in lower or "login" in lower)
        or ("xai_api_key" in lower and ("sign" in lower or "login" in lower or "auth" in lower))
        or "api_key" in lower and ("missing" in lower or "invalid" in lower or "required" in lower)
    ):
        return ErrorCategory.AUTH

    # --- 4.5 Account verification / eligibility (non-retryable) ---------------
    # Must come strictly BEFORE resource_exhausted so "Eligibility check
    # failed: RESOURCE_EXHAUSTED" lands here instead of triggering throttle retry.
    if (
        "eligibility check failed" in lower
        or "not eligible" in lower
        or "verify your account" in lower
    ):
        return ErrorCategory.ACCOUNT_VERIFY

    # --- 5. Third-party / account quota FIRST -------------------------------------
    # dmit's real stderr is "Third-party quota reached … Resets in 142h4m22s.
    # AGY_ERROR: RESOURCE_EXHAUSTED (code 429) …" — it must classify as a
    # long-term quota (zero retry), NOT as retryable resource_exhausted /
    # bare_429. Hence quota checks strictly precede all three of those.
    # Must still come AFTER context_too_large and account_verify.
    if _THIRD_PARTY_QUOTA_RE.search(lower):
        return ErrorCategory.THIRD_PARTY_QUOTA

    # A bare `Resets in Xs` hint is NOT by itself a long-term quota: short
    # windows (e.g. `Resets in 3s`, `Resets in 30s`) are retryable rate limits.
    # Only treat it as quota when the window is long (>= 600s / 10 minutes)
    # or an explicit `quota` keyword is also present. Never classify a plain
    # `rate limit` / `too many requests` message as quota via this hint.
    reset_seconds = _extract_reset_seconds(raw)
    has_rate_limit_feature = (
        "rate limit" in lower
        or "rate_limit" in lower
        or "too many requests" in lower
    )
    bare_reset_is_quota = (
        bool(_RESETS_IN_RE.search(lower))
        and (reset_seconds >= 600 or "quota" in lower)
        and not has_rate_limit_feature
    )

    if (
        "quota exceeded" in lower
        or "quota_exceeded" in lower
        or "exceeded your quota" in lower
        or "daily quota" in lower
        or "usage limit" in lower
        or "quota reached" in lower
        or bare_reset_is_quota
        or (
            "quota" in lower
            and (
                "exceed" in lower
                or "exhaust" in lower
                or "limit" in lower
                or "daily" in lower
                or "insufficient" in lower
            )
        )
    ):
        return ErrorCategory.QUOTA

    if (
        "resource_exhausted" in lower
        or "resource exhausted" in lower
    ):
        return ErrorCategory.RESOURCE_EXHAUSTED

    if (
        "rate limit" in lower
        or "rate_limit" in lower
        or "too many requests" in lower
    ):
        return ErrorCategory.RATE_LIMIT

    # Bare 429 fallback — word-boundary so "1429" / "x4290" do not match.
    if _WORD_429_RE.search(lower) or _HTTP_429_RE.search(lower):
        return ErrorCategory.BARE_429

    # --- 6. Agent stream interrupted ----------------------------------------------
    if (
        "subscriber fell behind updates" in lower
        or "connection to the agent was interrupted" in lower
        or "conversation update stream failed" in lower
        or bool(_STALLED_RE.search(lower))
    ):
        return ErrorCategory.AGENT_STREAM_INTERRUPTED

    # --- 7. Network ---------------------------------------------------------------
    if (
        "connection refused" in lower
        or "connection reset" in lower
        or "network is unreachable" in lower
        or "name or service not known" in lower
        or "temporary failure in name resolution" in lower
        or "ssl" in lower and ("error" in lower or "certificate" in lower)
        or "econnreset" in lower
        or "econnrefused" in lower
        or "fetch failed" in lower
        or "socket hang up" in lower
    ):
        return ErrorCategory.NETWORK

    # Cloudflare / reverse-proxy gateway blips (pig → Magpie over CF tunnel).
    if (
        _HTTP_5XX_NET_RE.search(lower)
        or "bad gateway" in lower
        or "service unavailable" in lower
    ):
        return ErrorCategory.NETWORK

    # --- 8. Timeout / cascade -----------------------------------------------------
    if "timeout waiting for cascade" in lower or "timeout waiting for response" in lower:
        return ErrorCategory.CASCADE_TIMEOUT

    # Magpie upstream stream idle timeout: "The backend sent nothing for
    # 570000 ms" (HTTP 504 surfaced by magpie-gemini-web waitTimer).
    if "sent nothing for" in lower:
        return ErrorCategory.CASCADE_TIMEOUT

    # Gateway timeouts (504 upstream, 524 Cloudflare origin timeout).
    if (
        _HTTP_5XX_TIMEOUT_RE.search(lower)
        or "gateway time-out" in lower
        or "gateway timeout" in lower
    ):
        return ErrorCategory.TIMEOUT

    if "timeout" in lower or "timed out" in lower or "deadline exceeded" in lower:
        return ErrorCategory.TIMEOUT

    # --- 9. Permission / misc specific --------------------------------------------
    if "permission" in lower and ("denied" in lower or "refuse" in lower or "rejected" in lower):
        return ErrorCategory.PERMISSION

    if (
        "no session found" in lower
        or "session not found" in lower
        or "failed to load session" in lower
        or "corrupt session" in lower
        or "not a valid pi session" in lower
        or "session: empty file" in lower
        or "session file" in lower
    ):
        return ErrorCategory.SESSION_NOT_FOUND

    if "model" in lower and (
        "not found" in lower
        or "unknown" in lower
        or "invalid" in lower
        or "does not exist" in lower
        or "unsupported" in lower
        or "not supported" in lower
        or "no such" in lower
    ):
        return ErrorCategory.MODEL_INVALID

    if "command not found" in lower or "not a command" in lower:
        return ErrorCategory.COMMAND_NOT_FOUND

    if "not found" in lower or "no such file" in lower or "enoent" in lower:
        return ErrorCategory.NOT_FOUND

    return ErrorCategory.UNKNOWN


def _render_cli_error(
    category: ErrorCategory,
    raw: str,
    *,
    backend: str = "",
    model: str = "",
) -> str:
    """Render the user-facing Chinese card for an already-classified error.

    Non-quota branches are pure rendering without credential/directory I/O
    (apart from existing diagnostic logging). ``quota`` / ``third_party_quota``
    branches use ``prefs.sanitize_optional_model_label`` for non-empty models:
    best-effort session credential redaction performs credential scanning and
    directory-resolution I/O; on first access ``get_session_dir()`` may create
    the session directory and write the ``.workspace`` marker. Exceptions are
    safely caught by the helpers.
    No classification or structured state; kept separate so
    ``build_cli_error_result`` can classify once and reuse both the card and
    the category without a second classification pass.
    ``raw`` is expected pre-cleaned and non-empty (defaults to ``未知错误``).
    """
    # --- category → user-facing copy -----------------------------------------------
    if category == "auth":
        cmd = (backend or "agy").strip() or "agy"
        return format_error(
            "未登录",
            f"当前 `{cmd}` 账号尚未登录或凭证失效，请到服务器运行 `{cmd}` 重新登录后再试。",
        )

    if category == "account_verify":
        cmd = (backend or "agy").strip() or "agy"
        return format_error(
            "账号需要验证",
            f"当前 `{cmd}` 账号未通过资格检查，请在服务器运行 `{cmd}` 按提示完成验证后重试。",
        )

    if category == "payload_too_large":
        return format_error(
            "请求内容过大",
            (
                "本次发送的内容超出服务端限制。\n"
                "如果已续聊很久，请发 `/new` 开始新会话；\n"
                "若新会话仍失败，请减少本次文字、图片或文件。"
            ),
        )

    if category == "context_too_large":
        return format_error(
            "会话内容过长",
            (
                "会话累积内容超出模型上下文限制。\n"
                "请发 `/new` 开始新会话后重试。"
            ),
        )

    if category == "invalid_argument":
        return format_error(
            "请求参数无效",
            "本次输入参数有误，请检查内容后重试。",
        )

    # --- third-party / account quota: long-term, zero retry -----------------------
    # Generic across all backends: the title names the exhausted scope (model
    # vs account) and the body names the exact backend/model plus the action
    # that backend actually supports (dsh has no /models).
    if category in ("third_party_quota", "quota"):
        from .prefs import sanitize_optional_model_label

        reset_hint = _extract_reset_hint_cn(raw)
        reset_part = f"（{reset_hint}）" if reset_hint else ""
        backend_name = (backend or "").strip()
        model_name = sanitize_optional_model_label(model)
        if model_name:
            title = "当前模型额度已用尽"
        elif not backend_name and not reset_hint:
            title = "额度已用尽"
        else:
            title = "当前账号额度已用尽"
        if backend_name and model_name:
            exhausted = f"当前 `{backend_name}` 模型 `{model_name}` 配额已达上限"
        elif model_name:
            exhausted = f"当前模型 `{model_name}` 配额已达上限"
        elif backend_name:
            exhausted = f"当前 `{backend_name}` 账号配额已达上限"
        else:
            exhausted = "当前账号或模型配额已达上限"
        if category == "third_party_quota":
            action = "发送 `/models` 切换至 Gemini 或其他模型，或发送 `/backend` 切换引擎。"
        elif backend_name.lower() == "dsh":
            action = "请稍后再试，或发送 `/backend` 切换其他引擎。"
        else:
            action = "发送 `/models` 切换其他模型，或发送 `/backend` 切换引擎。"
        return format_notice(
            title,
            f"{exhausted}{reset_part}。\n{action}",
        )

    # --- throttle / quota (🟡 notice style) ----------------------------------------
    if category == "resource_exhausted":
        return format_notice(
            "助手通道繁忙",
            "上游助手通道暂时限流或繁忙，请稍等片刻再试。",
        )

    if category == "rate_limit":
        return format_notice(
            "请求较多",
            "当前请求较多，请稍后再试。",
        )

    if category == "bare_429":
        return format_notice(
            "助手通道繁忙",
            "上游暂时限流或繁忙，请稍等片刻再试。",
        )

    if category == "network":
        return format_error("网络错误", "连不上服务，请检查网络后重试。")

    if category == "agent_stream_interrupted":
        return format_error(
            "助手连接中断",
            (
                "助手响应流意外中断。\n"
                "请发 `/new` 开始新会话或稍后再试。"
            ),
        )

    if category == "cascade_timeout":
        return format_error(
            "模型响应超时",
            "模型响应超时，请稍后重试或简化指令。",
        )

    if category == "permission":
        return format_error("权限不足", "没有执行该操作的权限。")

    if category == "timeout":
        return format_error("超时", "等待响应超时，请稍后重试。")

    if category == "session_not_found":
        return format_error(
            "会话不存在",
            "上一轮对话记录已过期，请重新发一次消息即可。",
        )

    if category == "model_invalid":
        return format_error("模型无效", "指定的模型不可用，请用 `/models` 查看后重选。")

    if category == "command_not_found":
        return format_error(
            "助手不可用",
            "助手程序未正确安装或配置，请检查服务器配置或发送 `/backend` 切换其它助手引擎。",
        )

    if category == "not_found":
        return format_error("未找到", "请求的资源或文件不存在。")

    # Unknown: fixed Chinese only — never echo English raw to WeChat users.
    # Log the cleaned detail server-side for diagnosis (already ANSI/HTML-stripped).
    if raw != "未知错误":
        logger.warning(
            "format_cli_error unknown detail backend=%s: %s",
            backend or "?",
            raw[:300],
        )
    return format_error(
        "执行失败",
        "这次没处理好，请稍后再试。若连续失败，可发送 `/new` 开启新对话或 `/backend` 切换引擎。",
    )


def format_cli_error(raw_message: str, *, backend: str = "", model: str = "") -> str:
    """Map backend stderr/JSON error text into a short Chinese user reply.

    Never put English raw blobs or internal path/env names into user text.
    Details stay in the server log only.  Preserved public signature for the
    many display-only call sites and card-format tests.
    """
    raw = clean_output(raw_message or "") or "未知错误"
    category = _classify_cli_error(raw, backend=backend)
    logger.info(
        "format_cli_error backend=%s category=%s",
        backend or "?",
        category,
    )
    return _render_cli_error(category, raw, backend=backend, model=model)


def build_cli_error_result(
    raw_message: str,
    *,
    backend: str = "",
    model: str = "",
    artifacts: list | None = None,
) -> RunResult:
    """Classify once and build a structured error ``RunResult``.

    Users get the same card as ``format_cli_error``; production control flow
    gets a reliable ``status`` / ``error_category`` to branch on.
    """
    raw = clean_output(raw_message or "") or "未知错误"
    category = _classify_cli_error(raw, backend=backend)
    logger.info(
        "format_cli_error backend=%s category=%s",
        backend or "?",
        category,
    )
    return RunResult(
        text=_render_cli_error(category, raw, backend=backend, model=model),
        artifacts=list(artifacts or []),
        status=status_for_category(category),
        error_category=category,
        backend=backend,
        raw_error=raw_message or "",
        model=model,
    )


def format_timeout_error(timeout: int, backend: str = "") -> str:
    """User-facing timeout bubble for run_* TimeoutError branches."""
    detail = (
        f"超过 {timeout} 秒未完成，已终止本次任务。"
        "建议将问题拆小后重试，或发送 `/new` 开启新对话。"
    )
    return format_error("处理超时", detail)


def build_timeout_result(timeout: int, backend: str = "") -> RunResult:
    """Structured ``RunResult`` for ``run_*`` TimeoutError branches."""
    return RunResult(
        text=format_timeout_error(timeout, backend),
        artifacts=[],
        status=RunStatus.TIMEOUT,
        error_category=ErrorCategory.TIMEOUT,
        backend=backend,
    )


def is_upstream_throttle_reply(text: str) -> bool:
    """True if *text* is a bridge-formatted 🟡 throttle/quota user reply.

    Requires a real style-B notice card (🟡 + **title**) so free-form model
    replies that merely mention e.g. ``**请求较多**`` do not trigger retry.
    Covers both short-window throttle and quota titles (caller decides policy).
    """
    if not is_bridge_formatted_reply(text):
        return False
    body = text.lstrip()
    if not body.startswith("🟡"):
        return False
    for title in THROTTLE_TITLES:
        if f"**{title}**" in body:
            return True
    return False


def is_upstream_quota_reply(text: str) -> bool:
    """True if *text* is a bridge-formatted 🟡 quota notice (not short-window)."""
    if not is_upstream_throttle_reply(text):
        return False
    return any(f"**{title}**" in text.lstrip() for title in QUOTA_TITLES)


def classify_upstream_failure(text: str) -> str | None:
    """Return ``\"throttle\"``, ``\"quota\"``, or None for non-upstream failures."""
    if not is_upstream_throttle_reply(text):
        return None
    if is_upstream_quota_reply(text):
        return "quota"
    return "throttle"


def format_upstream_retry_notice(retry_n: int, retry_max: int) -> str:
    """A: mid-flight retry notice (sent before backoff sleep)."""
    return format_notice(
        "上游繁忙，正在重试",
        f"第 {retry_n}/{retry_max} 次重试，请稍候…",
    )


_FENCE_LINE_RE = re.compile(r"^\s*(`{3,})([^`]*)$")


_FENCE_MAX_TAG = 48


def _fence_line_info(line: str) -> tuple[int, str] | None:
    """Return ``(n_ticks, lang)`` for a fence delimiter line, else ``None``.

    ``n_ticks`` is the opener's exact backtick count (>=3); the language tag is
    everything after it. A closer repeats >= n_ticks with only trailing
    whitespace, so an outer four-backtick fence can wrap three-backtick
    examples without inverting.
    """
    stripped = line.lstrip()
    m = _FENCE_LINE_RE.match(stripped)
    if not m:
        return None
    ticks = len(m.group(1))
    lang = m.group(2).strip()
    if lang and len(stripped) > _FENCE_MAX_TAG + ticks:
        # A very long language tag is still a valid opener: keep its leading
        # backtick run so the tail fence isn't mistaken for an opener.
        return ticks, lang[:_FENCE_MAX_TAG]
    return ticks, lang


def _is_fence_line(line: str) -> bool:
    return _fence_line_info(line) is not None


def _logical_fence_lines(text: str) -> list[int]:
    """Character offsets where a fence delimiter line starts in *text*."""
    offsets: list[int] = []
    i = 0
    n = len(text)
    while i < n:
        nl = text.find("\n", i)
        if nl < 0:
            nl = n
        line = text[i:nl]
        if _is_fence_line(line):
            offsets.append(i)
        i = nl + 1
    return offsets


def split_message_chunks(text: str, limit: int | None = None) -> list[str]:
    """Split a long reply into chunks under *limit* characters (prefer newlines).

    When a cut lands inside a Markdown fenced code block, the chunk is closed
    with ``\n``` `` and the next chunk reopens the fence with `` ```<lang>\n ``
    so every piece renders independently in WeChat. All chunks stay <= limit.
    Non-code text keeps the baseline cut-at-newline/space behaviour exactly.
    """
    if limit is None:
        limit = config.message_chunk_chars
    if limit <= 0:
        return [text or ""]
    text = text or ""
    if len(text) <= limit:
        return [text]

    n = len(text)
    fence_lines = _logical_fence_lines(text)
    # Source fence state at each delimiter line index. ````n_ticks```` is the
    # opener's exact backtick count; only a line with >= n_ticks backticks and
    # nothing but whitespace after them closes the block.
    fence_info: dict[int, tuple[int, str]] = {}
    fence_kind: dict[int, str] = {}
    src_ticks = 0
    for off in fence_lines:
        nl = text.find("\n", off)
        line = text[off:nl if nl >= 0 else n]
        ticks, lang = _fence_line_info(line)
        fence_info[off] = (ticks, lang)
        if not src_ticks:
            src_ticks = ticks
            fence_kind[off] = "open"
        elif ticks >= src_ticks and not lang:
            src_ticks = 0
            fence_kind[off] = "close"
        else:
            fence_kind[off] = "inert"  # nested example / too few ticks

    chunks: list[str] = []
    pos = 0
    # Logical fence state after repairs: whether the rendered stream is inside
    # a code block at the current source position, its language tag and ticks.
    logical_open = False
    logical_lang = ""
    logical_ticks = 3
    # Index into fence_lines already consumed.
    fi = 0
    while fi < len(fence_lines) and fence_lines[fi] < pos:
        fi += 1

    while pos < n:
        CLOSE = "\n" + "`" * logical_ticks + " "
        CLOSE_LEN = len(CLOSE)
        prefix = ""
        # chunk_open is the CURRENT chunk's actual open state, distinct from
        # the source stream's: only a chunk that emitted an opener (prefix or
        # source fence) may append a tail closer. A prefix reopens the fence
        # this chunk will close; otherwise the chunk starts outside any fence.
        chunk_open = False
        if logical_open:
            cand = "`" * logical_ticks + logical_lang + "\n"
            if len(cand) + CLOSE_LEN < limit:
                prefix = cand
                chunk_open = True
        budget = limit - len(prefix)
        # Reserve close room when already inside a fence or when a fence line
        # falls inside the upcoming window (it may open a block in this chunk).
        probe_end = min(n, pos + max(1, budget))
        fence_soon = fi < len(fence_lines) and fence_lines[fi] < probe_end
        reserve_close = logical_open or fence_soon
        cut_budget = budget - (CLOSE_LEN if reserve_close else 0)
        if cut_budget < 1:
            cut_budget = 1

        remaining = n - pos
        if remaining <= cut_budget:
            piece = text[pos:]
            if prefix and piece.startswith("\n"):
                piece = piece[1:]
            chunk = prefix + piece
            # Consume any source fence lines inside the final piece.
            while fi < len(fence_lines) and fence_lines[fi] < n:
                off = fence_lines[fi]
                if fence_kind[off] == "open":
                    logical_open = True
                    logical_ticks, logical_lang = fence_info[off]
                    chunk_open = True
                elif fence_kind[off] == "close":
                    logical_open = False
                    logical_lang = ""
                    chunk_open = False
                fi += 1
            CLOSE = "\n" + "`" * logical_ticks + " "
            if chunk_open and len(chunk) + len(CLOSE) <= limit:
                chunk += CLOSE
            chunks.append(chunk)
            break

        window_end = pos + cut_budget
        cut_rel = text.rfind("\n", pos, window_end) - pos
        if cut_rel <= 0 or cut_rel < cut_budget // 3:
            cut_rel = text.rfind(" ", pos, window_end) - pos
        if cut_rel <= 0 or cut_rel < cut_budget // 3:
            cut_rel = cut_budget

        # Consume every source fence line whose offset falls in [pos, cut_end)
        # to update the logical open state.
        cut_end = pos + cut_rel
        # If the cut lands inside a fence delimiter line (off, line_end] with
        # off > pos, move it back to off so the line is never torn apart.
        k = fi
        while k < len(fence_lines) and fence_lines[k] < cut_end:
            koff = fence_lines[k]
            knl = text.find("\n", koff)
            kline_end = knl if knl >= 0 else n
            if koff > pos and koff < cut_end <= kline_end:
                cut_end = koff
                break
            k += 1
        piece = text[pos:cut_end]
        if prefix and piece.startswith("\n"):
            piece = piece[1:]
        chunk = prefix + piece

        while fi < len(fence_lines) and fence_lines[fi] < cut_end:
            off = fence_lines[fi]
            if fence_kind[off] == "open":
                logical_open = True
                logical_ticks, logical_lang = fence_info[off]
                chunk_open = True
            elif fence_kind[off] == "close":
                logical_open = False
                logical_lang = ""
                chunk_open = False
            fi += 1
        CLOSE = "\n" + "`" * logical_ticks + " "

        if chunk_open and len(chunk) + len(CLOSE) <= limit:
            chunks.append(chunk + CLOSE)
        else:
            chunks.append(chunk)
        pos = cut_end

    return [c for c in chunks if c != ""] or [""]


_BARE_FILE_URI_RE = re.compile(r"file:///[^\s)\]}>]+")


_FILE_LINK_TARGET_RE = re.compile(
    r"\[((?:[^\[\]]|\[[^\[\]]*\])+)\](?:\((?:file:///|/|\.\.?/)(?:[^()\s]|\([^()\s]*\))+\))"
)


_FILE_LINK_TARGET_FALLBACK_RE = re.compile(
    r"\[([^\[\]]+)\]\((?:file:///|/|\.\.?/)[^)]+\)"
)


_TRAILING_PUNCT_CHARS = "。，！？；、：”’'\"）)]}>》」』〉…,.!?;:"


def _parse_bare_file_uri(raw: str) -> tuple[str, str]:
    """Parse bare file:/// URI and separate trailing CJK commentary / punctuation.

    Returns:
        tuple[str, str]: (clean_file_uri, trailing_kept_text)
    """
    cleaned = raw.rstrip(_TRAILING_PUNCT_CHARS)
    punct = raw[len(cleaned):]
    if cleaned.startswith("file://"):
        full_path = unquote(cleaned[len("file://"):])
        if full_path.startswith("/") and os.path.exists(full_path):
            return cleaned, punct
    last_slash = cleaned.rfind("/")
    cjk_kept = ""
    if last_slash != -1:
        basename = cleaned[last_slash + 1:]
        cjk_m = _ASCII_CJK_TAIL_RE.search(basename)
        if cjk_m:
            cjk_kept = _CJK_TAIL_RE.search(basename).group(0)
            cleaned = cleaned[:-len(cjk_kept)]
    return cleaned, cjk_kept + punct


def _strip_file_links(display: str) -> str:
    """Remove file:/// and absolute/relative link targets from display text
    so server paths never leak to WeChat users."""
    out = _FILE_LINK_TARGET_RE.sub(r"[\1]", display)
    out = _FILE_LINK_TARGET_FALLBACK_RE.sub(r"[\1]", out)

    def _replace_bare(m: re.Match) -> str:
        _, kept = _parse_bare_file_uri(m.group(0))
        return kept

    return _BARE_FILE_URI_RE.sub(_replace_bare, out)
