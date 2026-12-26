"""Compatibility facade re-exporting the split L0-L3 runner modules.

No business logic here: every symbol lives in ``workspace/proc/security/prefs/
cleanup/formatting/artifacts`` (or ``config/result``).  Kept so existing
``from .runner_common import X`` call sites and ``mock.patch(...X)`` tests keep
working.  Container globals and ``os`` are re-exported by identity.
"""

from __future__ import annotations

import logging
import os
import time
logger = logging.getLogger("wechatbridge.runner")

from .config import config, host_dsh_home, is_dsh_home_explicit
from .result import (
    ErrorCategory, RunResult, RunStatus, status_for_category,
    coerce_run_result, resolve_facade_attr,
)
from .proc import (
    _is_cli_binary_missing, _process_group_alive, terminate_process,
)
from .workspace import (
    MAX_ADD_DIRS, _WORKSPACE_MARKER, _workspace_child_names,
    _workspace_name_valid, _write_workspace_marker, clear_initialized,
    ensure_session_dir, get_dsh_private_dir, get_dsh_state_dir,
    is_first_message, mark_initialized, path_is_under,
    resolve_workspace_dir, validate_add_dir,
)
from .security import (
    _AT_TOKEN_RE, _AT_TRAILING_PUNCT, _CAND_CRED_CLEAN_CACHE,
    _CAND_CRED_CLEAN_CACHE_MAX, _COARSE_CLOCK_GUARD_NS, _CRED_CACHE_LOCK,
    _CRED_FILE_CACHE, _CRED_FILE_CACHE_MAX, _DANGEROUS_KEYWORDS,
    _ENV_NAME_SPLIT_RE, _KEY_SCAN_CHUNK, _LIVE_KEY_CLEAN_CACHE,
    _LIVE_KEY_CLEAN_CACHE_MAX, _SENSITIVE_ARTIFACT_DIR_NAMES,
    _SENSITIVE_ARTIFACT_FILE_NAMES, _SENSITIVE_ARTIFACT_PREFIXES,
    _SENSITIVE_PREFIXES, _SENSITIVE_SEGMENTS, _SENSITIVE_SUFFIXES,
    _existing_dsh_session_id_paths, _file_contains_live_key, _host_home,
    _is_cache_safe_age, _is_sensitive_env_name, _iter_live_magpie_keys,
    _live_key_in_path_names, _live_secret_in_bytes,
    _matches_session_secret_content, _ordered_cache_get,
    _ordered_cache_put, _redact_live_key, _sanitize_prompt_at_paths,
    _stat_sig, is_dangerous, is_sensitive_artifact_path, redact_sensitive_text, sanitize_env,
)
from .prefs import (
    BACKEND_SCOPED_KEYS, KNOWN_BACKENDS, _AGY_DEFAULT_SUFFIXES,
    _AGY_FAMILY_SUFFIXES, _AGY_LEVEL_ORDER, _AGY_SUFFIXES,
    _AGY_SUFFIX_FAMILIES, _AGY_XHIGH_SUFFIXES, _default_backend,
    _empty_backend_slot, _slot_from, apply_memory_to_active,
    canonical_agy_model, default_prefs, format_model_label, load_prefs,
    normalize_prefs, parse_model_effort, save_prefs, switch_backend_prefs,
    sync_active_to_memory, update_active_prefs,
)
from .cleanup import (
    _ACTIVE_PIG_LOCK, _ACTIVE_PIG_SESSIONS, _HISTORY_BRAIN_REL,
    _HISTORY_CODEX_SESSIONS_REL, _HISTORY_CONVERSATIONS_REL,
    _HISTORY_GROK_SESSIONS_REL, _HISTORY_KNOWLEDGE_REL,
    _HISTORY_PIG_SESSIONS_REL, _PIG_SESSION_CLEAN_LOCKS,
    _SESSION_TEMP_PIG_REL_DIRS, _SESSION_TEMP_REL_DIRS,
    _SQLITE_SIDECAR_TAILS, _clean_child_units, _clean_codex_sessions,
    _clean_conversation_dbs, _clean_grok_sessions, _clean_pig_sessions,
    _clean_pig_sessions_locked, _clean_pig_temp_root_7d,
    _clean_user_history, _clear_initialized_if_no_history,
    _delete_path_unit, _dir_has_any_file, _file_mtime,
    _is_dangling_symlink, _paths_newest_mtime, _pig_session_clean_lock,
    _pig_session_root_active, _pig_session_stable_key,
    _pig_sessions_tree_untrusted, _pig_sessions_user_dir,
    _pig_temp_root_untrusted, _register_active_pig_session,
    _remove_idle_unit, _remove_old_files_under, _sqlite_unit_key,
    _tree_newest_mtime, _try_rmdir_empty, _unlink_quiet,
    _unregister_active_pig_session, clean_session_data,
    clean_session_media,
)
from .artifacts import (
    ARTIFACT_FALLBACK_EXTENSIONS, _SNAPSHOT_EXCLUDE_TOP_LEVEL_NAMES,
    _SNAPSHOT_SKIP_DIR_NAMES, _snapshot_regular_files,
    collect_session_fallback_artifacts, merge_artifact_groups,
)
from .formatting import (
    ANSI_RE, EMPTY_REPLY, HTML_TAG_RE, QUOTA_TITLES,
    RETRYABLE_THROTTLE_TITLES, THROTTLE_TITLES, _ARTIFACT_FAIL_REASONS,
    _ASCII_CJK_TAIL_RE, _BARE_FILE_URI_RE, _BRIDGE_BUBBLE_HEADER_RE,
    _CJK_TAIL_RE, _CONTEXT_TOKEN_RE, _CTX_KW_RE, _FENCE_LINE_RE,
    _FENCE_MAX_TAG, _FILE_LINK_TARGET_FALLBACK_RE, _FILE_LINK_TARGET_RE,
    _FILE_URI_LINK_STRIP_FALLBACK_RE, _FILE_URI_LINK_STRIP_RE,
    _HTTP_413_RE, _HTTP_429_RE, _HTTP_5XX_NET_RE, _HTTP_5XX_TIMEOUT_RE,
    _ISAE_RE, _JSON_413_RE, _KNOWN_BRIDGE_BUBBLE_TITLES,
    _MD_FILE_LINK_EXTRACT_RE, _MULTI_NEWLINE_RE, _PAYLOAD_SIZE_RE,
    _RESETS_IN_RE, _RESET_PART_MAX_DIGITS, _RESET_PART_RE,
    _RESET_UNIT_SECONDS, _STALLED_RE, _THIRD_PARTY_QUOTA_RE,
    _TRAILING_PUNCT_CHARS, _WORD_401_RE, _WORD_429_RE, _classify_cli_error,
    _extract_reset_hint_cn, _extract_reset_seconds, _fence_line_info,
    _is_fence_line, _logical_fence_lines, _parse_bare_file_uri,
    _quote_detail, _render_cli_error, _strip_file_links,
    build_cli_error_result, build_timeout_result,
    classify_upstream_failure, clean_output,
    format_artifact_send_failure_notice, format_cli_error, format_error,
    format_info, format_notice, format_ok,
    format_oversized_artifact_notice, format_switch_ok,
    format_timeout_error, format_upstream_retry_notice, format_warn,
    is_bridge_formatted_reply, is_upstream_quota_reply,
    is_upstream_throttle_reply, split_message_chunks,
)

# Re-export the unwrapped impl so facade patches are visible to resolvers.
from .workspace import _ORIG_GET_SESSION_DIR as get_session_dir
