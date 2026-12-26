"""
wechatbridge Configuration Module
Settings with environment variable overrides.
"""

import os
import logging
import math
import threading
from urllib.parse import urlsplit

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
logger = logging.getLogger(__name__)


def _parse_env_file(path: str) -> None:
    """Parse a .env file and load variables into os.environ (does not override existing)."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    k, v = k.strip(), v.strip().strip("'\"")
                    if k and k not in os.environ:
                        os.environ[k] = v
    except Exception as e:
        logger.warning("Failed to load .env file %s: %s", path, e)


def _load_env_file():
    """Automatically load .env file if present (precedence: explicit > XDG per-instance > XDG shared > repo root)."""
    # 1. WECHATBRIDGE_ENV_FILE (explicit, highest priority)
    env_path = os.getenv("WECHATBRIDGE_ENV_FILE")
    if env_path:
        if os.path.exists(env_path):
            logger.info("加载 .env 文件: %s (由 WECHATBRIDGE_ENV_FILE 指定)", env_path)
            _parse_env_file(env_path)
        else:
            logger.warning("WECHATBRIDGE_ENV_FILE 指定的 .env 文件不存在: %s", env_path)
        return

    # 2. XDG_CONFIG_HOME/wechatbridge/<instance>.env + fallback to shared .env
    #    for keys not defined in <instance>.env (_parse_env_file never overrides
    #    keys already set in os.environ, so <instance>.env wins over shared .env).
    xdg_config = os.getenv("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
    instance = os.getenv("WECHATBRIDGE_INSTANCE", "default")
    instance_env = os.path.join(xdg_config, "wechatbridge", f"{instance}.env")
    shared_env = os.path.join(xdg_config, "wechatbridge", ".env")
    loaded_xdg = False
    if os.path.exists(instance_env):
        logger.info("加载 .env 文件: %s", instance_env)
        _parse_env_file(instance_env)
        loaded_xdg = True

    # 3. XDG_CONFIG_HOME/wechatbridge/.env (instance-independent shared)
    if os.path.exists(shared_env) and os.path.abspath(shared_env) != os.path.abspath(instance_env):
        logger.info("加载 .env 文件: %s", shared_env)
        _parse_env_file(shared_env)
        loaded_xdg = True

    if loaded_xdg:
        return

    # 4. (Deprecated) Package parent directory — repo root .env
    env_path = os.path.join(os.path.dirname(_BASE_DIR), ".env")
    if os.path.exists(env_path):
        logger.warning(
            "已废弃: .env 文件位于 %s，请迁移到 %s",
            env_path,
            os.path.join(xdg_config, "wechatbridge", f"{instance}.env"),
        )
        _parse_env_file(env_path)


_DEPRECATED_ENV: dict = {}  # "OLD_NAME": "NEW_NAME" — when old is set but new isn't, copy value and warn


def _apply_deprecated_env():
    """Apply deprecated env var mappings: copy old value to new name."""
    for old, new in _DEPRECATED_ENV.items():
        old_val = os.getenv(old)
        if old_val is not None and os.getenv(new) is None:
            os.environ[new] = old_val
            logger.warning("环境变量 %s 已废弃，请改用 %s（当前值已自动复制）", old, new)


_load_env_file()
_apply_deprecated_env()


def _env_int(name: str, default: int) -> int:
    val = os.getenv(name)
    if val is None:
        return default
    try:
        return int(val)
    except ValueError:
        logger.warning("Invalid %s=%r, falling back to %d", name, val, default)
        return default


def _env_float(name: str, default: float) -> float:
    val = os.getenv(name)
    if val is None:
        return default
    try:
        return float(val)
    except ValueError:
        logger.warning("Invalid %s=%r, falling back to %f", name, val, default)
        return default


def _env_bool_memory(name: str, default: bool = False) -> bool:
    """Parse a WECHATBRIDGE_MEMORY-style boolean with a one-shot WARNING on garbage."""
    raw = os.getenv(name)
    if raw is None:
        return default
    val = raw.strip().lower()
    if val in ("1", "true", "on", "yes"):
        return True
    if val in ("0", "false", "off", "no", ""):
        return False
    logger.warning("Invalid %s=%r, falling back to %s", name, raw, default)
    return default


def _env_int_list(name: str, default: str) -> list:
    """Parse comma-separated positive integers from env (e.g. backoff seconds)."""
    raw = os.getenv(name, default)
    out: list = []
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            n = int(part)
        except ValueError:
            logger.warning("Invalid %s item %r, skipping", name, part)
            continue
        if n < 0:
            logger.warning("Negative %s item %r, skipping", name, part)
            continue
        out.append(n)
    if out:
        return out
    # Fallback to default list if env was empty/invalid
    fallback: list = []
    for part in default.split(","):
        part = part.strip()
        if part:
            fallback.append(int(part))
    return fallback


# ---------------------------------------------------------------------------
# Instance identity — all per-instance paths derive from this
# ---------------------------------------------------------------------------
_instance = os.getenv("WECHATBRIDGE_INSTANCE", "default")
_instance_data_dir = os.path.join(
    os.path.expanduser("~"), ".local", "share", "wechatbridge", _instance
)


_DEFAULT_MAGPIE_BASE_URL = "https://magpie.hotkids.eu/v1"


def _validate_api_base_url(
    url: str,
    default_url: str,
    env_name: str,
    require_https_when_remote: bool = True,
) -> str:
    """Validate an API base URL carrying a key in a request header.

    Only https:// or loopback http:// is allowed; a public plain-http endpoint
    would expose the key in cleartext. Parsed with ``urlsplit`` so userinfo
    (``http://localhost:80@evil.example``) cannot smuggle a public host past
    the loopback check, and IPv6 loopback (``http://[::1]:8080``) is recognized.
    The URL is normalized (no trailing slash; keeps any path suffix such as
    ``/v1``). ``require_https_when_remote=False`` permits public http:// for
    key-less endpoints. Warnings name *env_name* (never the URL's key).
    """
    raw = (url or "").strip().rstrip("/")
    if not raw:
        return default_url
    try:
        parsed = urlsplit(raw)
    except (ValueError, TypeError):
        parsed = None
    if parsed is None or not parsed.hostname:
        logger.warning(
            "Invalid %s %r (must start with https:// or loopback http://); "
            "falling back to %s",
            env_name, url, default_url,
        )
        return default_url
    scheme = (parsed.scheme or "").lower()
    # Any userinfo (user:pass@) makes the destination host ambiguous for a
    # header-carried key — refuse it for both http and https.
    if parsed.username or parsed.password:
        logger.warning(
            "Invalid %s %r (userinfo not allowed); falling back to %s",
            env_name, url, default_url,
        )
        return default_url
    if scheme == "https":
        return raw
    if scheme == "http":
        host = (parsed.hostname or "").lower()
        if host in ("127.0.0.1", "localhost", "::1"):
            return raw
        if not require_https_when_remote:
            return raw
        logger.warning(
            "%s %r uses non-loopback http:// (would leak the API key in "
            "cleartext); falling back to %s",
            env_name, url, default_url,
        )
        return default_url
    logger.warning(
        "Invalid %s %r (must start with https:// or loopback http://); "
        "falling back to %s",
        env_name, url, default_url,
    )
    return default_url


def _validate_decision_threshold(val: float, raw_env: object = None) -> float:
    """Validate WECHATBRIDGE_RECALL_RERANK_DECISION_THRESHOLD in [0.05, 0.95]."""
    if not math.isfinite(val) or not (0.05 <= val <= 0.95):
        logger.warning(
            "Invalid WECHATBRIDGE_RECALL_RERANK_DECISION_THRESHOLD=%r, falling back to 0.5",
            raw_env if raw_env is not None else val,
        )
        return 0.5
    return float(val)


def _validate_rerank_provider(val: str | None) -> str:
    """Validate WECHATBRIDGE_RECALL_RERANK_PROVIDER in ('auto', 'gemini', 'systemone')."""
    if val is None or not str(val).strip():
        return "auto"
    norm = str(val).strip().lower()
    if norm not in ("auto", "gemini", "systemone"):
        logger.warning(
            "Invalid WECHATBRIDGE_RECALL_RERANK_PROVIDER=%r, falling back to 'auto'",
            val,
        )
        return "auto"
    return norm


def _validate_magpie_url(url: str) -> str:
    """Validate the Magpie base URL (kept signature + behaviour unchanged)."""
    return _validate_api_base_url(
        url, _DEFAULT_MAGPIE_BASE_URL, "WECHATBRIDGE_MAGPIE_BASE_URL"
    )


class AppConfig:
    # iLink base URL (no trailing slash)
    ilink_base_url: str = os.getenv("ILINK_BASE_URL", "https://ilinkai.weixin.qq.com")

    # Active CLI backend: "agy", "grok", "codex", "dsh", or "pig"
    # (global default; /backend writes the single-workspace preference)
    backend: str = os.getenv("WECHATBRIDGE_BACKEND", "agy").lower()
    if backend not in ("agy", "grok", "codex", "dsh", "pig"):
        logger.warning("Unknown backend %r, falling back to 'agy'", backend)
        backend = "agy"

    # agy CLI binary path
    agy_binary_path: str = os.getenv("AGY_BIN_PATH", "agy")  # default assumes in PATH

    # grok CLI binary path
    grok_binary_path: str = os.getenv("GROK_BIN_PATH", "grok")  # default assumes in PATH

    # codex CLI binary path
    codex_binary_path: str = os.getenv("CODEX_BIN_PATH", "codex")  # default assumes in PATH

    # dsh (DeepSeek Harness) CLI binary path
    dsh_binary_path: str = os.getenv("DSH_BIN_PATH", "dsh")  # default assumes in PATH

    # pig CLI binary path
    pig_binary_path: str = os.getenv("PIG_BIN_PATH", "pig")  # default assumes in PATH

    # pig execution timeout (seconds). Aligned with Magpie upstream stream
    # idle timeout (570000 ms); raise to ~585 to prefer the remote 504.
    pig_timeout: int = _env_int("PIG_TIMEOUT", 570)

    # Magpie (OpenAI-compatible) base URL for the pig backend.
    # Only https:// or loopback http:// is allowed — a plain public http://
    # endpoint would leak the Bearer key in cleartext.
    magpie_base_url: str = _validate_magpie_url(
        os.getenv("WECHATBRIDGE_MAGPIE_BASE_URL", "https://magpie.hotkids.eu/v1")
    )

    # Magpie API key for the pig backend (never logged / persisted).
    magpie_api_key: str = os.getenv("WECHATBRIDGE_MAGPIE_API_KEY") or os.getenv("MAGPIE_API_KEY", "")

    # dsh profile booted for one-shot tasks. The headless profile answers a
    # single task, prints the final assistant message, and exits.
    dsh_profile: str = os.getenv("DSH_PROFILE", "headless")

    # dsh execution timeout (seconds)
    dsh_timeout: int = _env_int("DSH_TIMEOUT", 600)

    # Explicit DSH_HOME passed to the dsh child process. Empty resolves via
    # precedence: WECHATBRIDGE_DSH_HOME > WECHATBRIDGE_HOST_HOME/.dsh > ~/.dsh.
    # Profiles and credentials are shared host-wide (same model as the grok
    # backend's machine-wide login).
    dsh_home: str = os.getenv("WECHATBRIDGE_DSH_HOME", "")

    # Bridge-managed long-term memory for the dsh backend. The headless
    # profile always starts a fresh session, so the bridge injects the user's
    # recent conversation history into every prompt to keep continuity.
    # Number of recent turns (user+assistant pairs) injected as context.
    dsh_memory_turns: int = _env_int("WECHATBRIDGE_DSH_MEMORY_TURNS", 10)
    # Max characters of injected memory context (older turns are dropped first).
    dsh_memory_chars: int = _env_int("WECHATBRIDGE_DSH_MEMORY_CHARS", 6000)

    # True persistent-session mode for the dsh backend (codex-style resume).
    # Requires the headless profile to mount the dsh-bridge-runner plugin
    # (reads DSH_BRIDGE_SESSION_ID / DSH_BRIDGE_TASK from the environment).
    # The single user keeps one dsh session id; every message RESUMES the same
    # session, so context accumulates without a window. /clear starts a fresh
    # session. When enabled, the windowed memory injection above is skipped.
    dsh_resume: bool = os.getenv("WECHATBRIDGE_DSH_RESUME", "false").lower() == "true"

    # Instance name (for multi-instance deployments)
    instance: str = _instance

    # Per-instance paths (derived from instance, can be overridden by explicit env vars)
    session_base_dir: str = os.getenv(
        "WECHATBRIDGE_SESSION_DIR",
        os.path.join(_instance_data_dir, "sessions"),
    )

    # Bridge-private dsh state directory (kept outside session_base_dir for isolation)
    dsh_state_dir: str = os.getenv(
        "WECHATBRIDGE_DSH_STATE_DIR",
        os.path.join(_instance_data_dir, "dsh_state"),
    )

    state_file_path: str = os.getenv(
        "WECHATBRIDGE_STATE_FILE",
        os.path.join(_instance_data_dir, ".ilink_state.json"),
    )

    qrcode_png_path: str = os.getenv(
        "WECHATBRIDGE_QRCODE_PATH",
        os.path.join(_instance_data_dir, "qrcode.png"),
    )

    qrcode_url_path: str = os.getenv(
        "WECHATBRIDGE_QRCODE_URL_FILE",
        os.path.join(_instance_data_dir, ".current_qrcode_url.txt"),
    )

    # Timeout for CLI execution (seconds) — default 600s; override via AGY_TIMEOUT
    agy_timeout: int = _env_int("AGY_TIMEOUT", 600)

    # QR code polling timeout (seconds)
    qrcode_poll_timeout: int = _env_int("QRCODE_POLL_TIMEOUT", 180)

    # QR code poll interval (seconds)
    qrcode_poll_interval: float = _env_float("QRCODE_POLL_INTERVAL", 1.5)

    # Log level
    log_level: str = os.getenv("LOG_LEVEL", "INFO")

    # iLink CDN base URL for image download
    cdn_base_url: str = os.getenv("WECHATBRIDGE_CDN_BASE", "https://novac2c.cdn.weixin.qq.com/c2c")

    # agy scratch directory (where agy writes generated files).
    # Default "" = disabled: the real agy scratch is <session_dir>/.gemini/
    # antigravity-cli/scratch (HOME is overridden per session), already handled
    # by _SESSION_TEMP_REL_DIRS.  Explicit AGY_SCRATCH_DIR keeps legacy behaviour.
    agy_scratch_dir: str = os.getenv("AGY_SCRATCH_DIR", "")

    # Global agy scratch retention days (TTL cleanup)
    scratch_retention_days: int = _env_int("AGY_SCRATCH_RETENTION_DAYS", 7)

    # Per-session temp cleanup (media, .cache, scratch/logs) — not dialogue history.
    # Defaults to the same value as scratch_retention_days.
    session_retention_days: int = _env_int(
        "WECHATBRIDGE_SESSION_RETENTION_DAYS",
        _env_int("AGY_SCRATCH_RETENTION_DAYS", 7),
    )

    # Dialogue history idle TTL: conversations/brain/grok sessions untouched this
    # many days are deleted. Active chats (files still updated) are kept.
    history_retention_days: int = _env_int(
        "WECHATBRIDGE_HISTORY_RETENTION_DAYS", 30
    )

    # Maximum outbound file size (bytes) — 100 MB, Tencent OpenClaw SDK limit
    max_outbound_file_bytes: int = _env_int("WECHATBRIDGE_MAX_OUTBOUND_BYTES", 100 * 1024 * 1024)

    # Maximum inbound image/file size after download (bytes) — default 20 MB
    max_inbound_file_bytes: int = _env_int("WECHATBRIDGE_MAX_INBOUND_BYTES", 20 * 1024 * 1024)

    # Maximum inbound video size (bytes) — default 100 MB, aligned with the
    # official iLink SDK (WEIXIN_MEDIA_MAX_BYTES in @tencent-weixin/openclaw-weixin).
    # Enforced on BOTH ciphertext and plaintext while streaming to disk.
    max_inbound_video_bytes: int = _env_int("WECHATBRIDGE_MAX_INBOUND_VIDEO_BYTES", 100 * 1024 * 1024)

    # Download timeout (seconds) for inbound video — larger than the 30s image/
    # file default because videos can reach the 100 MB cap on slow links.
    inbound_video_download_timeout: float = _env_float(
        "WECHATBRIDGE_INBOUND_VIDEO_TIMEOUT", 120.0
    )

    # WeChat text chunk size (characters) when splitting long replies
    message_chunk_chars: int = _env_int("WECHATBRIDGE_MESSAGE_CHUNK", 2000)

    # Extra roots allowed for /add-dir (comma-separated absolute paths).
    # Session dir is always allowed. Empty = only session dir (and its children).
    add_dir_roots: list = [
        os.path.expanduser(s.strip())
        for s in os.getenv("WECHATBRIDGE_ADD_DIR_ROOTS", "").split(",")
        if s.strip()
    ]

    # CDN upload timeout (seconds)
    cdn_upload_timeout: int = _env_int("CDN_UPLOAD_TIMEOUT", 120)

    # Periodic update check to PyPI
    update_check_enabled: bool = os.getenv("WECHATBRIDGE_UPDATE_CHECK", "true").lower() == "true"
    update_check_interval: int = _env_int("WECHATBRIDGE_UPDATE_CHECK_INTERVAL", 86400)

    # Enable /mcp slash command (agy MCP tool guidance)
    enable_mcp: bool = os.getenv("WECHATBRIDGE_ENABLE_MCP", "true").lower() == "true"

    # Enable /agent slash command (subagent invocation)
    enable_subagent: bool = os.getenv("WECHATBRIDGE_ENABLE_SUBAGENT", "true").lower() == "true"

    # Confirm gate: dangerous prompt confirmation (empty = fallback to hardcoded list)
    confirm_keywords: list = [
        kw.strip()
        for kw in os.getenv("WECHATBRIDGE_CONFIRM_KEYWORDS", "").split(",")
        if kw.strip()
    ]
    # TTL for pending confirmations (seconds)
    pending_confirm_ttl: int = _env_int("WECHATBRIDGE_PENDING_TTL", 300)
    # Confirmation keyword users must reply to execute dangerous prompt
    confirm_token: str = os.getenv("WECHATBRIDGE_CONFIRM_TOKEN", "y")

    # UX notices (default ON; set "0"/"false"/"no" to disable)
    # Progress notice: after a single message runs longer than
    # progress_notice_delay seconds, send a one-shot "still working" notice.
    progress_notice: bool = os.getenv("WECHATBRIDGE_PROGRESS_NOTICE", "true").lower() not in ("0", "false", "no")
    progress_notice_delay: float = _env_float("WECHATBRIDGE_PROGRESS_NOTICE_DELAY", 30.0)

    # Upstream throttle retries (A): the only remaining throttle mechanism in a
    # single-user, strictly serial pipeline. classify_upstream_failure() decides
    # whether a reply is a throttle/quota notice and the run is retried after a
    # backoff sleep.
    # Extra retries after the first attempt for short-window throttle (default 2 → 3 total)
    upstream_retry_max: int = _env_int("WECHATBRIDGE_UPSTREAM_RETRY_MAX", 2)
    # Extra retries for 额度相关 (default 0 — do not spam CLI)
    upstream_quota_retry_max: int = _env_int("WECHATBRIDGE_UPSTREAM_QUOTA_RETRY_MAX", 0)
    # Per-retry backoff seconds (indexed by failed attempt 0,1,2,…)
    upstream_backoff: list = _env_int_list("WECHATBRIDGE_UPSTREAM_BACKOFF", "2,5,12")

    # Persistent outbox for replies that iLink refused (expired context_token).
    # Flushed with the newest context_token when the next inbound message lands.
    pending_reply_path: str = os.getenv(
        "WECHATBRIDGE_PENDING_REPLY_FILE",
        os.path.join(_instance_data_dir, "pending_replies.json"),
    )
    # Outbox caps: oldest entries are dropped (with a WARNING) past either one.
    pending_reply_max_items: int = _env_int("WECHATBRIDGE_PENDING_REPLY_MAX_ITEMS", 30)
    pending_reply_max_bytes: int = _env_int("WECHATBRIDGE_PENDING_REPLY_MAX_BYTES", 1024 * 1024)

    # Batch message coalescing + early interrupt-and-merge
    batch_debounce_text_s: float = _env_float("WECHATBRIDGE_BATCH_DEBOUNCE_TEXT", 1.5)
    batch_debounce_media_s: float = _env_float("WECHATBRIDGE_BATCH_DEBOUNCE_MEDIA", 4.0)
    batch_debounce_max_s: float = _env_float("WECHATBRIDGE_BATCH_DEBOUNCE_MAX", 10.0)
    batch_max_images: int = _env_int("WECHATBRIDGE_BATCH_MAX_IMAGES", 9)
    interrupt_window_s: float = _env_float("WECHATBRIDGE_INTERRUPT_WINDOW", 30.0)

    # --- v1.18.0 persistent memory (default OFF: zero side effects) ----------
    # Master switch. Off => no directory, no provider/hook registration and
    # byte-for-byte identity in assemble_prompt.
    memory_enabled: bool = _env_bool_memory("WECHATBRIDGE_MEMORY", False)
    # Max injected historical items per turn (clamped 0..20).
    recall_max_items: int = max(0, min(20, _env_int("WECHATBRIDGE_RECALL_MAX_ITEMS", 3)))
    # UTF-8 byte budget for the whole injected memory block (clamped 0..8192).
    recall_budget_bytes: int = max(0, min(8192, _env_int("WECHATBRIDGE_RECALL_BUDGET_BYTES", 2400)))
    # Exponential time-decay half-life in days; <=0 falls back to 90 with WARNING.
    recall_half_life_days: float = _env_float("WECHATBRIDGE_RECALL_HALF_LIFE_DAYS", 90.0)
    if recall_half_life_days <= 0:
        logger.warning(
            "Invalid WECHATBRIDGE_RECALL_HALF_LIFE_DAYS=%r, falling back to 90.0",
            os.getenv("WECHATBRIDGE_RECALL_HALF_LIFE_DAYS"),
        )
        recall_half_life_days = 90.0
    # Max Hamming distance for an approximate image match (fallback 6 if out of 0..64).
    recall_image_hamming: int = _env_int("WECHATBRIDGE_RECALL_IMAGE_HAMMING", 6)
    if recall_image_hamming < 0 or recall_image_hamming > 64:
        logger.warning(
            "Invalid WECHATBRIDGE_RECALL_IMAGE_HAMMING=%r, falling back to 6",
            os.getenv("WECHATBRIDGE_RECALL_IMAGE_HAMMING"),
        )
        recall_image_hamming = 6
    # Recent-window exclusion: skip current-epoch turns within the most recent
    # K turns OR M minutes (0 disables that bound). Clamp negatives to 0.
    recall_exclude_recent_turns: int = max(
        0, _env_int("WECHATBRIDGE_RECALL_EXCLUDE_RECENT_TURNS", 10)
    )
    recall_exclude_recent_minutes: int = max(
        0, _env_int("WECHATBRIDGE_RECALL_EXCLUDE_RECENT_MINUTES", 30)
    )
    # Soft cap for on-disk media archives in MB (0 = keep no disk copies).
    memory_media_max_mb: int = max(0, _env_int("WECHATBRIDGE_MEMORY_MEDIA_MAX_MB", 2048))
    # UTF-8 byte cap for a stored reply (floor 256 bytes).
    memory_reply_max_bytes: int = max(256, _env_int("WECHATBRIDGE_MEMORY_REPLY_MAX_BYTES", 16384))

    # --- v1.19.0 persistent memory phase 2 (default OFF: zero new behaviour) --
    # Pluggable embedding provider. "none" keeps v1.18.1 behaviour exactly.
    embed_provider: str = os.getenv("WECHATBRIDGE_EMBED_PROVIDER", "none").strip().lower()
    if embed_provider not in ("none", "gemini", "openai-compatible"):
        logger.warning(
            "Invalid WECHATBRIDGE_EMBED_PROVIDER=%r, falling back to 'none'",
            os.getenv("WECHATBRIDGE_EMBED_PROVIDER"),
        )
        embed_provider = "none"
    # Embedding model / dimensionality (768 = gemini-embedding-2 default).
    embed_model: str = os.getenv("WECHATBRIDGE_EMBED_MODEL", "gemini-embedding-2").strip()
    embed_dim: int = _env_int("WECHATBRIDGE_EMBED_DIM", 768)
    if embed_dim < 1 or embed_dim > 4096:
        logger.warning(
            "Invalid WECHATBRIDGE_EMBED_DIM=%r, falling back to 768",
            os.getenv("WECHATBRIDGE_EMBED_DIM"),
        )
        embed_dim = 768
    # Keys are header-only (x-goog-api-key / Authorization: Bearer), never in a URL.
    gemini_api_key: str = os.getenv("WECHATBRIDGE_GEMINI_API_KEY", "").strip()
    gemini_base_url: str = _validate_api_base_url(
        os.getenv("WECHATBRIDGE_GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta"),
        "https://generativelanguage.googleapis.com/v1beta",
        "WECHATBRIDGE_GEMINI_BASE_URL",
    )
    # OpenAI-compatible endpoint: loopback http allowed even with a key set;
    # public http:// is only valid without a key (never leak a Bearer token).
    openai_embed_api_key: str = os.getenv("WECHATBRIDGE_OPENAI_EMBED_API_KEY", "").strip()
    _openai_embed_url_raw = os.getenv(
        "WECHATBRIDGE_OPENAI_EMBED_BASE_URL", "http://127.0.0.1:11434/v1"
    )
    _openai_embed_default = "http://127.0.0.1:11434/v1"
    openai_embed_base_url: str = _validate_api_base_url(
        _openai_embed_url_raw,
        _openai_embed_default,
        "WECHATBRIDGE_OPENAI_EMBED_BASE_URL",
        require_https_when_remote=bool(openai_embed_api_key),
    )
    # Default to the local-Ollama model, NOT embed_model (which defaults to the
    # Gemini id): an unset WECHATBRIDGE_OPENAI_EMBED_MODEL must never send
    # "gemini-embedding-2" to an OpenAI-compatible endpoint (reviewer #6).
    openai_embed_model: str = (
        os.getenv("WECHATBRIDGE_OPENAI_EMBED_MODEL", "").strip()
        or "nomic-embed-text"
    )
    # Fuzzy-zone LLM rerank (off by default). No effect when embed_provider=none.
    recall_rerank_enabled: bool = _env_bool_memory("WECHATBRIDGE_RECALL_RERANK", False)
    recall_rerank_provider: str = _validate_rerank_provider(
        os.getenv("WECHATBRIDGE_RECALL_RERANK_PROVIDER")
    )
    recall_rerank_api_key: str = os.getenv("WECHATBRIDGE_RECALL_RERANK_API_KEY", "").strip()
    recall_rerank_base_url_configured: bool = bool(
        os.environ.get("WECHATBRIDGE_RECALL_RERANK_BASE_URL", "").strip()
    )
    recall_rerank_base_url: str = _validate_api_base_url(
        os.getenv("WECHATBRIDGE_RECALL_RERANK_BASE_URL", ""),
        "",
        "WECHATBRIDGE_RECALL_RERANK_BASE_URL",
        require_https_when_remote=bool(recall_rerank_api_key),
    )
    recall_rerank_model: str = (
        os.getenv("WECHATBRIDGE_RECALL_RERANK_MODEL", "gemini-decision-1").strip()
        or "gemini-decision-1"
    )
    recall_rerank_decision_threshold: float = _validate_decision_threshold(
        _env_float("WECHATBRIDGE_RECALL_RERANK_DECISION_THRESHOLD", 0.5),
        os.getenv("WECHATBRIDGE_RECALL_RERANK_DECISION_THRESHOLD"),
    )
    # Total recall deadline in seconds; 0 => unlimited (legacy callers pass None).
    recall_timeout_s: float = _env_float("WECHATBRIDGE_RECALL_TIMEOUT_S", 3.0)
    if not math.isfinite(recall_timeout_s) or not (0.5 <= recall_timeout_s <= 30.0):
        logger.warning(
            "Invalid WECHATBRIDGE_RECALL_TIMEOUT_S=%r, falling back to 3.0",
            os.getenv("WECHATBRIDGE_RECALL_TIMEOUT_S"),
        )
        recall_timeout_s = 3.0
    # Daily token budget for embedding + rerank (0 = unlimited).
    embed_daily_token_limit: int = _env_int("WECHATBRIDGE_EMBED_DAILY_TOKEN_LIMIT", 500000)
    if embed_daily_token_limit < 0:
        logger.warning(
            "Invalid WECHATBRIDGE_EMBED_DAILY_TOKEN_LIMIT=%r, falling back to 500000",
            os.getenv("WECHATBRIDGE_EMBED_DAILY_TOKEN_LIMIT"),
        )
        embed_daily_token_limit = 500000
    # Max rows held in the in-memory float32 matrix cache (floor 64).
    embed_cache_max_rows: int = max(
        64, _env_int("WECHATBRIDGE_EMBED_CACHE_MAX_ROWS", 20000)
    )

    # Per-modality three-tier cosine thresholds (low <= high, 0 < x <= 1).
    # text<->text (planner 0.58/0.75 from 0.810/0.682/0.524 measured data).
    recall_vec_text_low: float = _env_float("WECHATBRIDGE_RECALL_VEC_TEXT_LOW", 0.58)
    recall_vec_text_high: float = _env_float("WECHATBRIDGE_RECALL_VEC_TEXT_HIGH", 0.75)
    # image<->image (same object, different capture); 0.62/0.78 pending live calibration.
    recall_vec_image_low: float = _env_float("WECHATBRIDGE_RECALL_VEC_IMAGE_LOW", 0.62)
    recall_vec_image_high: float = _env_float("WECHATBRIDGE_RECALL_VEC_IMAGE_HIGH", 0.78)
    # image<->text cross-modal (compressed cosine cone; 0.33/0.40).
    recall_vec_cross_low: float = _env_float("WECHATBRIDGE_RECALL_VEC_CROSS_LOW", 0.33)
    recall_vec_cross_high: float = _env_float("WECHATBRIDGE_RECALL_VEC_CROSS_HIGH", 0.40)
    for _env, _low, _high, _def_low, _def_high in (
        ("TEXT", recall_vec_text_low, recall_vec_text_high, 0.58, 0.75),
        ("IMAGE", recall_vec_image_low, recall_vec_image_high, 0.62, 0.78),
        ("CROSS", recall_vec_cross_low, recall_vec_cross_high, 0.33, 0.40),
    ):
        if not (0.0 < _low <= _high <= 1.0):
            logger.warning(
                "Invalid WECHATBRIDGE_RECALL_VEC_%s thresholds (%r, %r), "
                "falling back to (%r, %r)",
                _env, _low, _high, _def_low, _def_high,
            )
            if _env == "TEXT":
                recall_vec_text_low, recall_vec_text_high = _def_low, _def_high
            elif _env == "IMAGE":
                recall_vec_image_low, recall_vec_image_high = _def_low, _def_high
            else:
                recall_vec_cross_low, recall_vec_cross_high = _def_low, _def_high
    del _env, _low, _high, _def_low, _def_high


    # ---- active .part registry (delegates to module-level leaf state) ----
    @staticmethod
    def register_active_part(path: str) -> None:
        _register_active_part(path)

    @staticmethod
    def unregister_active_part(path: str) -> None:
        _unregister_active_part(path)

    @staticmethod
    def is_active_part(path: str) -> bool:
        return _is_active_part(path)


config = AppConfig()


# Instance-scoped path kinds (seam 4).  "data"/"scratch" are derived from the
# *current* ``config.instance`` at call time (not the import-time ``_instance``)
# so multi-instance tests can patch ``config.instance`` dynamically.  The rest
# map to explicitly configurable fields, preserving every env-var override.
# Directory-valued kinds: the configured path IS a directory and must exist
# with tight perms.  File-valued kinds: only the parent directory is created.
_DIR_KINDS = ("data", "sessions", "dsh_state", "scratch", "memory")
_FILE_KINDS = ("state", "qrcode", "qrcode_url", "pending_replies", "ref_index")
_INSTANCE_KINDS = _DIR_KINDS + _FILE_KINDS


def _instance_data_dir_for(instance: str) -> str:
    return os.path.join(
        os.path.expanduser("~"), ".local", "share", "wechatbridge", instance
    )


def instance_path(self, kind: str) -> str:
    """Return the instance-scoped path for *kind* (KeyError for unknown kinds)."""
    if kind == "data":
        return _instance_data_dir_for(self.instance)
    if kind == "scratch":
        return os.path.join(_instance_data_dir_for(self.instance), "scratch")
    if kind == "memory":
        return os.path.join(_instance_data_dir_for(self.instance), "memory")
    if kind == "ref_index":
        return os.path.join(_instance_data_dir_for(self.instance), "ref_index.json")
    if kind == "sessions":
        return self.session_base_dir
    if kind == "dsh_state":
        return self.dsh_state_dir
    if kind == "state":
        return self.state_file_path
    if kind == "qrcode":
        return self.qrcode_png_path
    if kind == "qrcode_url":
        return self.qrcode_url_path
    if kind == "pending_replies":
        return self.pending_reply_path
    raise KeyError(kind)


def ensure_instance_dir(self, kind: str) -> str:
    """Ensure *kind*'s directory exists (0700) and return its configured path.

    Directory kinds get the path itself created+chmodded; file kinds only get
    their parent directory created.  Unknown kinds raise ``KeyError`` via
    ``instance_path``.
    """
    path = self.instance_path(kind)
    target = path if kind in _DIR_KINDS else (os.path.dirname(os.path.abspath(path)) or ".")
    if target and target != ".":
        os.makedirs(target, exist_ok=True)
        os.chmod(target, 0o700)
    return path


# Attach the instance-path helpers to AppConfig without changing construction.
AppConfig.instance_path = instance_path
AppConfig.ensure_instance_dir = ensure_instance_dir


def ensure_runtime_dirs() -> None:
    """Create dir-valued instance paths and file-valued paths' parents (0700).

    ``sessions`` and ``dsh_state`` are created as directories themselves; the
    four file kinds only get their parent created.  ``scratch`` is intentionally
    NOT created eagerly — it is only created when explicitly requested via
    ``ensure_instance_dir("scratch")`` (and ``data`` remains lazily created by
    its consumers).
    """
    for kind in ("sessions", "dsh_state") + _FILE_KINDS:
        cfg_path = config.instance_path(kind)
        path = cfg_path if kind in _DIR_KINDS else (os.path.dirname(os.path.abspath(cfg_path)) or ".")
        if not path or path == ".":
            continue
        try:
            os.makedirs(path, exist_ok=True)
            os.chmod(path, 0o700)
        except OSError as e:
            logger.warning("Failed to ensure runtime dir %s: %s", path, e)


def _normalized_dsh_home() -> tuple[bool, str]:
    """Single normalization helper for DSH_HOME.

    Returns:
        tuple[bool, str]: (is_explicit, normalized_abs_path)
    """
    raw = getattr(config, "dsh_home", "")
    val = raw.strip() if raw else ""
    if not val:
        host_home = os.environ.get("WECHATBRIDGE_HOST_HOME") or os.path.expanduser("~")
        return False, os.path.abspath(os.path.join(host_home, ".dsh"))
    return True, os.path.abspath(os.path.expanduser(val))


def host_dsh_home() -> str:
    """Machine-wide DeepSeek Harness home used by dsh child process and session cleanup.

    Precedence: ``WECHATBRIDGE_DSH_HOME`` (config.dsh_home) > ``WECHATBRIDGE_HOST_HOME/.dsh`` > ``~/.dsh``.
    """
    return _normalized_dsh_home()[1]


def is_dsh_home_explicit() -> bool:
    """True when WECHATBRIDGE_DSH_HOME (config.dsh_home) was explicitly configured."""
    return _normalized_dsh_home()[0]


# ---- Process-local registry of in-flight video ``.part`` writes ----
# The hourly TTL sweep (retention_days=0 makes its cutoff == now) must never
# delete a temp that a live download still holds open.  Lives here (a leaf
# module with no upward deps) so both inbound_media and cleanup can use it
# without introducing an import cycle.
ACTIVE_PART_PATHS: set[str] = set()
ACTIVE_PART_LOCK = threading.Lock()


def _register_active_part(path: str) -> None:
    with ACTIVE_PART_LOCK:
        ACTIVE_PART_PATHS.add(os.path.normpath(os.path.abspath(path)))


def _unregister_active_part(path: str) -> None:
    with ACTIVE_PART_LOCK:
        ACTIVE_PART_PATHS.discard(os.path.normpath(os.path.abspath(path)))


def _is_active_part(path: str) -> bool:
    """True when *path* is a ``.part`` currently held open by a download."""
    try:
        key = os.path.normpath(os.path.abspath(path))
        with ACTIVE_PART_LOCK:
            return key in ACTIVE_PART_PATHS
    except Exception:
        return False


# Public aliases (module-level; ``config`` is an AppConfig instance whose
# staticmethods delegate here).
register_active_part = _register_active_part
unregister_active_part = _unregister_active_part
is_active_part = _is_active_part

