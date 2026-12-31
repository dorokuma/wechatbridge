"""L2 per-user preference persistence (``prefs.json``) and model canonicalisation."""

from __future__ import annotations

import json
import os
import re
import secrets

from .config import config
from .result import resolve_facade_attr
from .workspace import get_session_dir

import logging
logger = logging.getLogger("wechatbridge.runner.prefs")


KNOWN_BACKENDS = ("agy", "grok", "codex", "dsh", "pig")


BACKEND_SCOPED_KEYS = ("model", "effort", "mode")

KNOWN_RP_PROVIDERS = ("agy", "gemini", "openai")
RP_DIRECT_PROVIDERS = ("gemini", "openai")
KNOWN_RP_EFFORTS = ("", "off", "low", "medium", "high")

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_RP_KEY_CMD_RE = re.compile(r"^(\s*/rp\s+api\s+key\s+)(.+)$", re.IGNORECASE | re.DOTALL)
_RP_KEY_PREFIX_RE = re.compile(r"^\s*/rp\s+api\s+key(?:\s|$)", re.IGNORECASE)


def mask_secret(key: str) -> str:
    """Mask an API key for logs and status cards (e.g. AIza***9x2f, sk-***1234)."""
    if not isinstance(key, str):
        return ""
    cleaned = _CONTROL_CHARS_RE.sub("", key).strip()
    if not cleaned:
        return ""
    if len(cleaned) <= 4:
        return "***"
    if len(cleaned) <= 8:
        return f"{cleaned[:2]}***"
    if cleaned.startswith("sk-"):
        return f"sk-***{cleaned[-4:]}"
    if cleaned.startswith("AIza"):
        return f"AIza***{cleaned[-4:]}"
    return f"{cleaned[:4]}***{cleaned[-4:]}"


def is_rp_api_key_command(text: str) -> bool:
    """Return True if text is a `/rp api key ...` command (used to keep secrets out of ref_index/logs)."""
    return isinstance(text, str) and bool(_RP_KEY_PREFIX_RE.match(text))


def redact_rp_api_key_command(text: str) -> str:
    """Redact all trailing arguments of `/rp api key ...` before logging."""
    if not isinstance(text, str) or not text:
        return ""
    m = _RP_KEY_CMD_RE.match(text)
    if not m:
        return text
    prefix, rest = m.group(1), m.group(2)
    stripped_rest = rest.strip()
    if stripped_rest.lower() in ("clear", "reset", "off", "none", "unset"):
        return text
    return f"{prefix}{mask_secret(stripped_rest)}"


def _sanitize_rp_str(value, *, max_len: int = 256, secret: bool = False) -> str:
    if secret:
        raw = value if isinstance(value, str) else ""
    else:
        raw = _coerce_pref_str(value)
    cleaned = _CONTROL_CHARS_RE.sub("", raw).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len]
    return cleaned


def _empty_rp_provider_slot() -> dict:
    return {"base_url": "", "api_key": "", "model": "", "effort": ""}


def _normalize_rp_provider_slot(data) -> dict:
    if not isinstance(data, dict):
        return _empty_rp_provider_slot()
    effort = _sanitize_rp_str(data.get("effort"), max_len=16).lower()
    if effort not in KNOWN_RP_EFFORTS:
        effort = ""
    return {
        "base_url": _sanitize_rp_str(data.get("base_url"), max_len=512),
        "api_key": _sanitize_rp_str(data.get("api_key"), max_len=512, secret=True),
        "model": _sanitize_rp_str(data.get("model"), max_len=128),
        "effort": effort,
    }


def _default_rp_api() -> dict:
    return {
        "provider": "",
        "gemini": _empty_rp_provider_slot(),
        "openai": _empty_rp_provider_slot(),
    }


def _normalize_rp_api(data) -> dict:
    if not isinstance(data, dict):
        return _default_rp_api()
    raw_provider = _sanitize_rp_str(data.get("provider"), max_len=16).lower()
    provider = raw_provider if raw_provider in KNOWN_RP_PROVIDERS else ""
    return {
        "provider": provider,
        "gemini": _normalize_rp_provider_slot(data.get("gemini")),
        "openai": _normalize_rp_provider_slot(data.get("openai")),
    }


def _default_backend() -> str:
    b = getattr(config, "backend", "agy") or "agy"
    return b if b in KNOWN_BACKENDS else "agy"


def _empty_backend_slot() -> dict:
    return {"model": "", "effort": "", "mode": ""}


def _coerce_pref_str(value) -> str:
    """Coerce a backend-scoped preference value (model/effort/mode) to str.

    None, booleans, and containers (list/dict) collapse to ``""``; strings and
    non-bool numeric scalars convert safely to stripped strings so top-level
    and ``by_backend`` slots share identical ``str`` invariants.
    """
    if isinstance(value, str):
        return value.strip()
    if value is None or isinstance(value, (bool, list, dict)):
        return ""
    if isinstance(value, (int, float)):
        return str(value).strip() if value else ""
    return ""


def _slot_from(data) -> dict:
    """Normalize a by_backend slot to model/effort/mode strings."""
    if not isinstance(data, dict):
        return _empty_backend_slot()
    return {
        "model": _coerce_pref_str(data.get("model")),
        "effort": _coerce_pref_str(data.get("effort")),
        "mode": _coerce_pref_str(data.get("mode")),
    }


def default_prefs() -> dict:
    """Fresh prefs: empty model/effort/mode means CLI built-in default."""
    backend = _default_backend()
    return {
        "model": "",
        "effort": "",
        "mode": "",
        "add_dirs": [],
        "backend": backend,
        "rp_mode": False,
        "rp_api": _default_rp_api(),
        "by_backend": {b: _empty_backend_slot() for b in KNOWN_BACKENDS},
    }


def normalize_prefs(data: dict | None) -> dict:
    """Fill defaults, migrate flat prefs → by_backend, ensure structure.

    Migration (no by_backend yet): copy top-level model/effort/mode into the
    *current* backend slot only; other backends stay empty (project default).
    """
    base = default_prefs()
    if not isinstance(data, dict):
        return base

    backend = data.get("backend") or base["backend"]
    if backend not in KNOWN_BACKENDS:
        backend = base["backend"]

    model = _coerce_pref_str(data.get("model"))
    effort = _coerce_pref_str(data.get("effort"))
    mode = _coerce_pref_str(data.get("mode"))

    add_dirs = data.get("add_dirs", [])
    if not isinstance(add_dirs, list):
        add_dirs = []

    raw_by = data.get("by_backend")
    if isinstance(raw_by, dict):
        by_backend = {b: _slot_from(raw_by.get(b)) for b in KNOWN_BACKENDS}
        # Keep any extra backend keys only if well-formed (forward-compatible)
        for k, v in raw_by.items():
            if k not in by_backend and isinstance(v, dict):
                by_backend[k] = _slot_from(v)
    else:
        # Legacy flat file: attribute current active fields to current backend only
        by_backend = {b: _empty_backend_slot() for b in KNOWN_BACKENDS}
        by_backend[backend] = {
            "model": model or "",
            "effort": effort or "",
            "mode": mode or "",
        }

    return {
        "model": model or "",
        "effort": effort or "",
        "mode": mode or "",
        "add_dirs": add_dirs,
        "backend": backend,
        "rp_mode": bool(data.get("rp_mode", False)),
        "rp_api": _normalize_rp_api(data.get("rp_api")),
        "by_backend": by_backend,
    }


def sync_active_to_memory(prefs: dict) -> None:
    """Write top-level model/effort/mode into by_backend[current backend]."""
    backend = prefs.get("backend") or _default_backend()
    if backend not in KNOWN_BACKENDS:
        backend = _default_backend()
        prefs["backend"] = backend
    by = prefs.setdefault("by_backend", {})
    if not isinstance(by, dict):
        by = {}
        prefs["by_backend"] = by
    slot = _empty_backend_slot()
    for k in BACKEND_SCOPED_KEYS:
        slot[k] = _coerce_pref_str(prefs.get(k))
    by[backend] = slot
    # Ensure sibling backends exist
    for b in KNOWN_BACKENDS:
        if b not in by or not isinstance(by.get(b), dict):
            by[b] = _empty_backend_slot()


def apply_memory_to_active(prefs: dict, backend: str) -> None:
    """Load by_backend[backend] into top-level model/effort/mode.

    Empty slot → empty active fields (CLI default / project default).
    """
    if backend not in KNOWN_BACKENDS:
        backend = _default_backend()
    by = prefs.get("by_backend") if isinstance(prefs.get("by_backend"), dict) else {}
    slot = _slot_from(by.get(backend))
    for k in BACKEND_SCOPED_KEYS:
        prefs[k] = _coerce_pref_str(slot.get(k))


def switch_backend_prefs(prefs: dict, new_backend: str) -> tuple[str, str]:
    """Snapshot current backend memory, switch, restore target memory.

    Returns (old_backend, new_backend). Mutates prefs in place.
    First visit to a backend leaves model/effort/mode empty (CLI default).
    """
    if new_backend not in KNOWN_BACKENDS:
        raise ValueError(f"unknown backend: {new_backend}")
    old = prefs.get("backend") or _default_backend()
    if old not in KNOWN_BACKENDS:
        old = _default_backend()
    # Persist whatever is active under the backend we are leaving
    prefs["backend"] = old
    sync_active_to_memory(prefs)
    prefs["backend"] = new_backend
    apply_memory_to_active(prefs, new_backend)
    # Keep target slot materialised even if empty
    sync_active_to_memory(prefs)
    return old, new_backend


def update_active_prefs(**fields) -> dict:
    """Load prefs, update top-level fields, mirror into current backend memory, save.

    Use for /model, /planning and any backend-scoped preference change.
    Unknown keys are still written to the top level (e.g. add_dirs) but only
    model/effort/mode are mirrored into by_backend.
    """
    prefs = load_prefs()
    for k, v in fields.items():
        if v is None:
            prefs[k] = "" if k in BACKEND_SCOPED_KEYS else v
        else:
            prefs[k] = v
    if any(k in BACKEND_SCOPED_KEYS for k in fields):
        sync_active_to_memory(prefs)
    save_prefs(prefs)
    return prefs


def sanitize_optional_model_label(model: str) -> str:
    """Sanitize a model label, keeping an unspecified model empty.

    Strict ASCII whitelist over the space-stripped value: anything outside
    ``[A-Za-z0-9@._:/+-]`` (backticks, newlines/tabs, invisible characters
    like U+2800/U+034F, fullwidth lookalikes, backslashes) is rejected
    outright, so no non-Cf trick can hide an absolute path or split a live
    key to dodge redaction. Provider namespaces (including @cf/...) are
    model IDs, not absolute paths.
    """
    if not isinstance(model, str):
        model = _coerce_pref_str(model)
    invalid = "未知（无效模型名）"
    if len(model) > 128:
        return invalid
    if not model or model.strip(" ") == "":
        return ""
    stripped = model.strip(" ")
    if not re.fullmatch(r"[A-Za-z0-9@._:/+-]+", stripped):
        return invalid
    if stripped.startswith("/") or re.search(r"[@:]/|[A-Za-z]:/", stripped):
        return invalid
    # Keep the security scanner out of prefs' module-initialisation graph.
    from .security import redact_sensitive_text

    try:
        session_dir = get_session_dir()
    except (OSError, ValueError):
        session_dir = ""
    if redact_sensitive_text(stripped, session_dir=session_dir) != stripped:
        return invalid
    return stripped


def format_model_label(model: str) -> str:
    """Render a safe model label, with a display default for unspecified models."""
    return sanitize_optional_model_label(model) or "默认（未指定）"


def load_prefs() -> dict:
    """Load the single-workspace preferences (normalized + migrated).

    After normalize, active model/effort/mode are re-aligned from
    by_backend[current] so a stale top-level field cannot outlive memory.
    """
    session_dir = get_session_dir()
    prefs_path = os.path.join(session_dir, "prefs.json")
    try:
        if os.path.exists(prefs_path):
            with open(prefs_path, "r") as f:
                data = json.load(f)
            prefs = normalize_prefs(data)
            apply_memory_to_active(prefs, prefs.get("backend") or _default_backend())
            return prefs
    except (OSError, json.JSONDecodeError) as e:
        logger.warning("Failed to load prefs: %s", e)
    return default_prefs()


def save_prefs(prefs: dict) -> None:
    """Save the single-workspace preferences to prefs.json."""
    session_dir = get_session_dir()
    os.makedirs(session_dir, exist_ok=True)
    prefs_path = os.path.join(session_dir, "prefs.json")
    try:
        payload = normalize_prefs(prefs)
        # Prefer caller's active fields / backend / add_dirs / by_backend
        for k in BACKEND_SCOPED_KEYS:
            if k in prefs:
                payload[k] = _coerce_pref_str(prefs.get(k))
        if prefs.get("backend") in KNOWN_BACKENDS:
            payload["backend"] = prefs["backend"]
        if isinstance(prefs.get("add_dirs"), list):
            payload["add_dirs"] = prefs["add_dirs"]
        if isinstance(prefs.get("by_backend"), dict):
            for b, slot in prefs["by_backend"].items():
                payload["by_backend"][b] = _slot_from(slot)
            for b in KNOWN_BACKENDS:
                payload["by_backend"].setdefault(b, _empty_backend_slot())
        if "rp_mode" in prefs:
            payload["rp_mode"] = bool(prefs.get("rp_mode"))
        if "rp_api" in prefs:
            payload["rp_api"] = _normalize_rp_api(prefs.get("rp_api"))
        # Current backend slot always mirrors active model/effort/mode
        sync_active_to_memory(payload)
        # tmp + os.replace 原子写，随机后缀 + O_CREAT|O_EXCL|O_NOFOLLOW + 0600 保护可能存在的 API Key
        tmp_path = f"{prefs_path}.tmp.{os.getpid()}.{secrets.token_hex(6)}"
        open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        tmp_created = False
        try:
            fd = os.open(tmp_path, open_flags, 0o600)
            tmp_created = True
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, prefs_path)
            tmp_created = False
        finally:
            if tmp_created:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
        try:
            os.chmod(prefs_path, 0o600)
        except OSError:
            pass
        # Keep caller's dict in sync with what was written
        prefs.update(payload)
    except OSError as e:
        logger.error("Failed to save prefs: %s", e)


def parse_model_effort(model: str) -> tuple[str, str | None]:
    """Split 'gemini-3.6-flash-high' -> ('gemini-3.6-flash', 'high').

    Returns (base_model, embedded_effort) where embedded_effort is None if
    the model name does not end with -high, -medium, or -low (strictly 3-tier
    for codex/grok so real model names like ``gpt-5.1-codex-max`` are never
    mis-split).
    """
    for suffix in ("-high", "-medium", "-low"):
        if model.endswith(suffix) and len(model) > len(suffix):
            base = model[: -len(suffix)]
            effort = suffix[1:]  # strip leading dash
            return base, effort
    return model, None


_AGY_SUFFIX_FAMILIES = frozenset({
    "gemini-4-neon",
    "gemini-4-carbon",
    "gemini-4-hydrogen",
    "claude-opus-5-5",
    "claude-sonnet-5-5",
})


_AGY_DEFAULT_SUFFIXES = frozenset({"low", "medium", "high"})


_AGY_XHIGH_SUFFIXES = frozenset({"low", "medium", "high", "xhigh"})


_AGY_FAMILY_SUFFIXES: dict[str, frozenset] = {
    "gemini-4-neon": _AGY_XHIGH_SUFFIXES,
    "gemini-4-hydrogen": _AGY_XHIGH_SUFFIXES,
}


_AGY_LEVEL_ORDER = ("low", "medium", "high", "xhigh", "max")


_AGY_SUFFIXES = ("-low", "-medium", "-high", "-xhigh", "-max")


def canonical_agy_model(model: str, effort: str | None) -> str:
    """Return an agy model id guaranteed to exist in `agy models` (or a bare
    alias agy can resolve); never fabricate an id.

    Rules:
      - model carries a recognized level suffix (`-low`/`-medium`/`-high`/
        `-xhigh`/`-max`):
          * known family + level it ships -> keep the id verbatim (model
            wins over any separate effort value); warns when a stored
            effort disagrees with the suffix.
          * known family + level it does not ship -> clamp to the family's
            highest shipped level with a warning.
          * unknown family -> strip the suffix with a warning and treat
            the base as an unknown model (never forward a suffixed id we
            cannot verify).
      - known family + any other trailing word (e.g. a typo'd level like
        `-ultra`) -> warn and fall back to the bare family alias.
      - known suffix family + valid effort -> append '-' + effort; levels
        not shipped for that family clamp to the family's highest shipped
        level (default: ``high``) with a warning.
      - known suffix family + no effort -> pass the bare family alias
        through; agy resolves its own default level.
      - unknown model -> pass through verbatim; if effort is set, warn that
        it is dropped (we never suffix unknown names).
      - empty model -> return ''.
    """
    m = (model or "").strip()
    if not m:
        return ""
    e = (effort or "").strip().lower()
    # Strip/resolve trailing level-looking suffixes first. Loop so chained
    # suffixes (e.g. "foo-xhigh-xhigh") fully unwind.
    while True:
        stripped = False
        for s in _AGY_SUFFIXES:
            if m.endswith(s) and len(m) > len(s):
                base, level = m[: -len(s)], s[1:]
                if base in _AGY_SUFFIX_FAMILIES:
                    allowed = _AGY_FAMILY_SUFFIXES.get(base, _AGY_DEFAULT_SUFFIXES)
                    if level in allowed:
                        # Real shipped id; the model's own suffix wins over
                        # any separately stored effort (model wins).
                        if e and e != level:
                            logger.warning(
                                "stored effort %r is not applied: model id %r "
                                "already carries suffix %r and the model name "
                                "takes precedence",
                                e, m, level,
                            )
                        return m
                    ceiling = max(
                        allowed, key=_AGY_LEVEL_ORDER.index
                    )
                    logger.warning(
                        "agy model id %r carries level %r that family %s does "
                        "not ship; clamping to %r (highest available: %s)",
                        m, level, base, f"{base}-{ceiling}",
                        ", ".join(sorted(allowed)),
                    )
                    return f"{base}-{ceiling}"
                logger.warning(
                    "agy model %r carries level suffix %r but %r is not a "
                    "verified suffix family; stripping the suffix instead of "
                    "forwarding an unverifiable id",
                    m, level, base,
                )
                m = base
                stripped = True
                break
        if not stripped:
            break
    # No recognized level suffix: a known family followed by any other
    # trailing word (typo'd level, e.g. "gemini-4-argon-ultra") still must
    # not go out verbatim — fall back to the bare family alias.
    for fam in _AGY_SUFFIX_FAMILIES:
        if m.startswith(fam + "-"):
            logger.warning(
                "agy model %r looks like family %s plus unrecognized level "
                "%r; falling back to bare family alias %r",
                m, fam, m[len(fam) + 1 :], fam,
            )
            m = fam
            break
    if m in _AGY_SUFFIX_FAMILIES:
        if e in ("low", "medium", "high", "xhigh", "max"):
            allowed = _AGY_FAMILY_SUFFIXES.get(m, _AGY_DEFAULT_SUFFIXES)
            if e not in allowed:
                ceiling = max(allowed, key=_AGY_LEVEL_ORDER.index)
                logger.warning(
                    "agy model %s does not ship effort %r; clamping to %r "
                    "(highest available: %s)",
                    m, e, ceiling, ", ".join(sorted(allowed)),
                )
                e = ceiling
            return f"{m}-{e}"
        # No effort (or unrecognized value): bare alias is valid; agy
        # resolves its default level server-side.
        return m
    if e in ("low", "medium", "high", "xhigh", "max"):
        logger.warning(
            "effort %r ignored for unknown agy model %r: suffix folding only "
            "applies to known families %s; passing the model name verbatim",
            e, m, sorted(_AGY_SUFFIX_FAMILIES),
        )
    return m
