"""grok (Grok Build CLI) runner with per-user session isolation.

Mirrors agy.py's interface: run_grok(), handle_grok_slash_command(),
ensure_grok_dir(), get_session_dir() — all imported from runner_common.
"""

import asyncio
import json
import logging
import os
import re
import shutil
import stat
import tempfile
import time
import urllib.parse

from .config import config
from .security import _write_persona_atomic, redact_sensitive_text
from .runner_common import (
    get_session_dir, ensure_session_dir, is_first_message, mark_initialized, clear_initialized,
    clean_output, load_prefs, save_prefs, is_dangerous, parse_model_effort,
    sanitize_env, terminate_process, update_active_prefs,
    format_error, format_cli_error, format_timeout_error, format_model_label, EMPTY_REPLY, validate_add_dir,
    build_cli_error_result, build_timeout_result,
    format_ok, format_warn, format_info, format_switch_ok,
    path_is_under, MAX_ADD_DIRS, is_sensitive_artifact_path, _sanitize_prompt_at_paths,
    _is_cli_binary_missing,
)
from .result import ErrorCategory, RunResult, RunStatus

logger = logging.getLogger("grok_runner")

# execve 单参数上限（Linux MAX_ARG_STRLEN = 128KB），留安全余量
_MAX_ARG_BYTES = 120 * 1024
# 人格文本上限（与 pig.py 对齐，防止 --rules 撑爆 execve argv）
_MAX_PERSONA_CHARS = 8000

# grok CLI 写文件工具名（新旧混用）。只用这些调用的 path 抽产物会漏掉
# 经 run_terminal_command 生成的 pdf/docx，所以后面还有目录扫描兜底。
_GROK_WRITE_TOOLS = frozenset({
    "write",
    "edit",
    "str_replace",
    "search_replace",
    "Write",
    "Edit",
    "StrReplace",
    "SearchReplace",
})
_GROK_PATH_KEYS = ("file_path", "path", "target_file")
_GROK_PASSTHROUGH_ENV = ("XAI_API_KEY",)
_GROK_SKIP_DIR_NAMES = frozenset({
    ".grok",
    ".gemini",
    ".codex",
    ".pig",
    ".pi",
    ".dsh",
    ".ssh",
    ".gnupg",
    ".git",
    "__pycache__",
    "node_modules",
    "venv",
    ".venv",
    "cache",
    ".cache",
    "images",
    "files",
})

# Top-level inbound dirs: skipped ONLY as direct children of session_dir so a
# nested output dir (e.g. output/videos/report.pdf) is NOT excluded.
_GROK_TOP_LEVEL_SKIP_DIR_NAMES = frozenset({"videos"})
_GROK_SKIP_FILE_NAMES = frozenset({
    "prefs.json",
    "grok_persona.txt",
})


# ---------------------------------------------------------------------------
# Per-user .grok directory setup
# ---------------------------------------------------------------------------

def _host_grok_dir() -> str:
    """Host-level ~/.grok (bridge process home), not the per-user session HOME.

    Auth/login is machine-wide; conversation state stays under the session dir.
    Override with WECHATBRIDGE_HOST_HOME if the service home is not the login home.
    """
    host_home = os.environ.get("WECHATBRIDGE_HOST_HOME") or os.path.expanduser("~")
    return os.path.join(host_home, ".grok")


def _session_auth_is_regular(path: str) -> bool:
    """True if path exists as a regular file (lstat, no symlink follow)."""
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


_GROK_AUTH_FIELDS = frozenset({
    "key", "api_key", "apikey", "xai_api_key",
    "access_token", "refresh_token", "id_token", "token",
    "session_token", "oauth_token",
})


def _has_valid_grok_auth_fields(obj, *, depth: int = 0) -> bool:
    """True iff *obj* is a JSON dict containing at least one non-empty credential string."""
    if depth > 4 or not isinstance(obj, dict) or not obj:
        return False
    for k, v in obj.items():
        if isinstance(v, str) and v.strip() and str(k).strip().lower() in _GROK_AUTH_FIELDS:
            return True
        if isinstance(v, dict) and _has_valid_grok_auth_fields(v, depth=depth + 1):
            return True
    return False


def _validate_grok_auth_file(path: str) -> bool:
    """Read and validate a candidate grok auth.json before promoting to host."""
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > 1024 * 1024:
            return False
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return False
    return _has_valid_grok_auth_fields(data)


def _pgid_of(p) -> int | None:
    """Return child process group id (setsid => pgid == pid), or None if unavailable."""
    if p is None or not hasattr(os, "setsid"):
        return None
    pid = getattr(p, "pid", None)
    return pid if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 else None


def _atomic_copy_auth(src: str, dst: str) -> bool:
    """Atomically copy src -> dst (same-dir temp file + os.replace).

    The temp file lives in dirname(dst) to stay on the same filesystem.
    Never logs auth file content — only paths and the failure reason.
    """
    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(
            dir=os.path.dirname(dst), prefix=".auth.json.", suffix=".tmp"
        )
        with os.fdopen(fd, "wb") as fout:
            with open(src, "rb") as fin:
                shutil.copyfileobj(fin, fout)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, dst)
        tmp_path = None
        return True
    except OSError as e:
        logger.error("Atomic copy auth -> %s failed: %s", dst, e)
        return False
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _promote_session_auth(grok_dir: str) -> bool:
    """Treat a regular session auth.json as refreshed credentials.

    The CLI refreshes tokens via temp-file + rename; the rename replaces the
    session symlink with a regular file, so the new credentials (incl. the
    rotated refresh token) exist only in the session while host keeps the
    already-revoked old ones. Promote the session file back to host
    atomically, then re-link the session to the host file. The session
    file is never unlinked when the copy fails or the non-empty
    validation fails; after a successful copy the re-link step does
    unlink the session file and rebuild the symlink (the new credentials
    already live in host at that point, so no data is lost). Creates the
    host dir (0o700) when missing.
    """
    dest = os.path.join(grok_dir, "auth.json")
    if not _session_auth_is_regular(dest):
        return True
    host = os.path.join(_host_grok_dir(), "auth.json")
    host_dir = os.path.dirname(host)
    try:
        if not os.path.isdir(host_dir):
            os.makedirs(host_dir, mode=0o700, exist_ok=True)
    except OSError as e:
        logger.error("Cannot create host grok dir %s: %s", host_dir, e)
        return False
    try:
        if os.path.getsize(dest) <= 0:
            logger.warning(
                "Refusing to promote empty session auth %s (host %s untouched)",
                dest,
                host,
            )
            return False
    except OSError as e:
        logger.error("Cannot stat session auth %s: %s", dest, e)
        return False
    if not _validate_grok_auth_file(dest):
        logger.warning(
            "Refusing to promote invalid/corrupt session auth %s (host %s untouched)",
            dest,
            host,
        )
        return False
    if not _atomic_copy_auth(dest, host):
        logger.error(
            "Promote session auth failed; keeping %s (host %s untouched)", dest, host
        )
        return False
    try:
        host_real = os.path.realpath(host)
        os.unlink(dest)
        os.symlink(host_real, dest)
        logger.info("Promoted session auth.json -> %s", host_real)
        return True
    except OSError as e:
        logger.error("Re-link %s after promote failed: %s", dest, e)
        return False


def _sync_grok_auth(grok_dir: str) -> bool:
    """Make session .grok/auth.json track the host login credentials.

    CLI refresh writes HOME/.grok/auth.json via temp-file + rename; the
    rename replaces a session symlink with a regular file, so refreshed
    credentials (incl. the rotated refresh token) land only in the session
    while host keeps the old, already-revoked ones. A regular session
    auth.json is therefore always treated as newer credentials: promote it
    back to host atomically, then re-link the session to the host file. On
    promote failure the session file is never unlinked. Falls back to copy2
    if symlink is not possible.
    Returns True if credentials are available for the child process.
    """
    auth_src = os.path.join(_host_grok_dir(), "auth.json")
    auth_dst = os.path.join(grok_dir, "auth.json")

    # 普通文件 = CLI rename 拆掉 symlink 后留下的更新凭证，先回流 host
    if _session_auth_is_regular(auth_dst):
        if not _promote_session_auth(grok_dir):
            # promote 失败：session 文件是唯一的新凭证，绝不 unlink
            return os.path.isfile(auth_dst)

    if not os.path.isfile(auth_src):
        logger.warning("Host grok auth missing: %s", auth_src)
        return False

    try:
        src_real = os.path.realpath(auth_src)
        if os.path.islink(auth_dst) or os.path.exists(auth_dst):
            try:
                if os.path.realpath(auth_dst) == src_real and os.path.isfile(auth_dst):
                    return True
            except OSError:
                pass
            try:
                os.unlink(auth_dst)
            except OSError:
                # Windows or busy file — try overwrite via copy below
                pass

        try:
            os.symlink(src_real, auth_dst)
            logger.info("Linked session auth.json -> %s", src_real)
            return True
        except OSError as e:
            logger.warning("symlink auth.json failed (%s), falling back to copy", e)
            shutil.copy2(auth_src, auth_dst)
            os.chmod(auth_dst, 0o600)
            return True
    except OSError as e:
        logger.warning("Failed to sync auth.json into %s: %s", grok_dir, e)
        return False


def ensure_grok_dir() -> str:
    """Ensure per-user .grok directory with auth credentials.

    Creates session/.grok/ for grok config and conversations.
    Always syncs host auth.json (symlink preferred) so login state matches
    the machine-level `grok login`, not a stale one-shot copy.
    Returns session_dir path (for use as HOME when running grok).
    """
    session_dir = ensure_session_dir()
    grok_dir = os.path.join(session_dir, ".grok")
    os.makedirs(grok_dir, exist_ok=True)
    try:
        os.chmod(grok_dir, 0o700)
    except OSError:
        pass

    _sync_grok_auth(grok_dir)

    return session_dir


def _grok_has_credentials() -> bool:
    """True if the grok child can authenticate: host auth.json or XAI_API_KEY."""
    if os.path.isfile(os.path.join(_host_grok_dir(), "auth.json")):
        return True
    key = os.environ.get("XAI_API_KEY")
    return bool(key and str(key).strip())


def _apply_grok_runtime_env(env: dict) -> dict:
    """Re-inject grok auth env after sanitize_env (which strips *API_KEY).

    Host `grok login` uses ~/.grok/auth.json (symlinked into the session).
    Headless alternative is XAI_API_KEY on the bridge process; without this
    passthrough the child always sees "Not signed in".
    """
    for key in _GROK_PASSTHROUGH_ENV:
        val = os.environ.get(key)
        if val:
            env[key] = val
    return env


# ---------------------------------------------------------------------------
# Persona persistence (via --rules injection)
# ---------------------------------------------------------------------------

def _persona_path(session_dir: str) -> str:
    return os.path.join(session_dir, "grok_persona.txt")


def _read_persona(session_dir: str) -> str:
    """Read persona content for --rules injection (capped at _MAX_PERSONA_CHARS)."""
    path = _persona_path(session_dir)
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return f.read(_MAX_PERSONA_CHARS + 1024).strip()[:_MAX_PERSONA_CHARS]
        except OSError:
            return ""
    return ""


def handle_grok_persona(args: str) -> str:
    """Handle /persona command for grok backend.

    Stores persona text in grok_persona.txt (capped at _MAX_PERSONA_CHARS),
    injected via --rules at run time.
    Subcommands: set <content>, show, clear, reset (same as clear for grok).
    """
    session_dir = get_session_dir()
    persona_path = _persona_path(session_dir)

    parts = args.strip().split(maxsplit=1)
    subcmd = parts[0].lower() if parts else ""
    rest = parts[1] if len(parts) > 1 else ""

    # set or implicit content
    if subcmd == "set" and rest:
        try:
            content = rest[:_MAX_PERSONA_CHARS]
            _write_persona_atomic(persona_path, content.encode("utf-8"))
            return format_ok('人格文档已更新')
        except OSError as e:
            logger.error("Failed to write persona: %s", e)
            return format_error('写入人格文档失败')
    elif subcmd and subcmd not in ("show", "clear", "reset", "set"):
        # No subcommand → treat whole args as content
        try:
            content = args.strip()[:_MAX_PERSONA_CHARS]
            _write_persona_atomic(persona_path, content.encode("utf-8"))
            return format_ok('人格文档已更新')
        except OSError as e:
            logger.error("Failed to write persona: %s", e)
            return format_error('写入人格文档失败')

    # show
    if subcmd == "show":
        if not os.path.exists(persona_path):
            return "（未设置人格文档）"
        try:
            with open(persona_path, "r", encoding="utf-8") as f:
                val = f.read()
            if len(val) > 1500:
                val = val[:1500] + "\n\n（已截断至前1500字符）"
            return val or "（空文档）"
        except OSError as e:
            logger.error("Failed to read persona: %s", e)
            return format_error('读取人格文档失败')

    # clear
    if subcmd == "clear":
        if os.path.exists(persona_path):
            try:
                os.remove(persona_path)
                return format_ok('人格文档已清除')
            except OSError as e:
                logger.error("Failed to clear persona: %s", e)
                return format_error('清除人格文档失败')
        return format_info('本就无人格文档')

    # reset (grok has no global default persona; same as clear)
    if subcmd == "reset":
        if os.path.exists(persona_path):
            try:
                os.remove(persona_path)
                return format_ok('人格已重置')
            except OSError as e:
                logger.error("Failed to reset persona: %s", e)
                return format_error('重置人格文档失败')
        return format_info('本就无人格文档')

    # empty args
    return format_info('/persona 用法', '- `/persona <内容>` 设置\n- `/persona show` 查看\n- `/persona clear` 清除\n- `/persona reset` 重置')


# ---------------------------------------------------------------------------
# Command builder (pure function for testability)
# ---------------------------------------------------------------------------

def _build_grok_command(prompt: str, prefs: dict, first: bool, persona_content: str = "") -> list:
    """Build grok CLI argv list. Pure function — does not execute.

    Flag mapping (agy → grok):
      --dangerously-skip-permissions → --always-approve
      --effort                       → --reasoning-effort
      --mode plan                    → --permission-mode plan
      -c                             → --continue
      (persona via GEMINI.md)        → --rules <content>
    """
    cmd = [config.grok_binary_path, "--output-format", "json"]

    mode = prefs.get("mode", "")
    if mode == "plan":
        cmd += ["--permission-mode", "plan"]
    else:
        cmd += ["--always-approve"]

    model = prefs.get("model", "")
    effort = prefs.get("effort", "")
    if model:
        base_model, embedded_effort = parse_model_effort(model)
        if embedded_effort and effort:
            cmd += ["--model", base_model, "--reasoning-effort", effort]
        elif embedded_effort:
            cmd += ["--model", model]
        else:
            cmd += ["--model", model]
            if effort:
                cmd += ["--reasoning-effort", effort]
    elif effort:
        cmd += ["--reasoning-effort", effort]

    # Persona injection via --rules
    if persona_content:
        cmd += ["--rules", persona_content]

    # Session continuation
    if not first:
        cmd += ["--continue"]

    cmd += ["-p", prompt]
    return cmd


def _has_grok_session(session_dir: str) -> bool:
    """Check if a grok session exists for this cwd (for --continue safety).

    grok --continue looks for the most recent session under
    .grok/sessions/<url-encoded-cwd>/.  If that directory is empty or
    missing, --continue will fail with "No session found".
    """
    grok_sessions = os.path.join(session_dir, ".grok", "sessions")
    cwd_encoded = urllib.parse.quote(session_dir, safe="")
    cwd_dir = os.path.join(grok_sessions, cwd_encoded)
    if not os.path.isdir(cwd_dir):
        return False
    try:
        for session_name in os.listdir(cwd_dir):
            session_path = os.path.join(cwd_dir, session_name)
            if os.path.isdir(session_path):
                try:
                    with os.scandir(session_path) as it:
                        if any(it):
                            return True
                except OSError:
                    pass
    except OSError:
        pass
    return False


# ---------------------------------------------------------------------------
# Artifact extraction from chat_history.jsonl
# ---------------------------------------------------------------------------

def _grok_tool_path(args) -> str:
    """Path from a grok write/edit tool argument object."""
    if not isinstance(args, dict):
        return ""
    for key in _GROK_PATH_KEYS:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _resolve_grok_artifact_path(
    fp: str,
    session_dir: str,
    since: float,
    seen: set,
    artifacts: list,
    allowed_roots: list | None = None,
) -> None:
    """Resolve one candidate path and append if it is inside allowed roots & fresh."""
    if not fp:
        return
    if not os.path.isabs(fp):
        fp = os.path.join(session_dir, fp)
    try:
        fp = os.path.realpath(fp)
    except (OSError, ValueError):
        return
    roots = list(dict.fromkeys(r for r in ([session_dir] + list(allowed_roots or [])) if r))
    if roots and not any(path_is_under(fp, r) for r in roots):
        return
    # mtime pre-filter BEFORE the credential content scan: old files
    # never need sensitive scanning.
    try:
        if since and os.path.getmtime(fp) < since - 2.0:
            return
    except OSError:
        return
    if is_sensitive_artifact_path(fp, session_dir):
        return
    key = (os.path.basename(fp), fp)
    if key not in seen:
        seen.add(key)
        artifacts.append(key)


def _extract_grok_artifacts(
    session_dir: str,
    session_id: str,
    since: float = 0.0,
    start_offset: int = 0,
    allowed_roots: list | None = None,
) -> list:
    """Extract (name, abs_path) tuples from grok session chat_history.jsonl.

    grok stores sessions under $HOME/.grok/sessions/<url-encoded-cwd>/<session-id>/.
    The chat_history.jsonl contains structured tool_calls with path arguments
    from write/edit operations.

    ``since``: 只收录 mtime >= since 的文件——chat_history.jsonl 跨轮累积，
    不过滤的话 --continue 会话每轮都会把历史文件重发一遍。

    Falls back to empty list on any error (never blocks text reply).
    """
    grok_sessions = os.path.join(session_dir, ".grok", "sessions")
    cwd_encoded = urllib.parse.quote(session_dir, safe="")
    session_path = os.path.join(grok_sessions, cwd_encoded, session_id)
    chat_history = os.path.join(session_path, "chat_history.jsonl")

    if not os.path.exists(chat_history):
        logger.debug("No chat_history.jsonl at %s", chat_history)
        return []

    artifacts = []
    seen = set()
    # Optional byte offset: only parse lines appended this turn. If the file
    # was rebuilt/truncated (offset > size), fall back to reading from 0.
    # Binary mode + byte-level seek avoids splitting a multi-byte UTF-8 char.
    offset = max(0, int(start_offset or 0))
    try:
        file_size = os.path.getsize(chat_history)
        if offset > file_size:
            offset = 0
        with open(chat_history, "rb") as f:
            if offset:
                # Only discard the first line when the offset lands mid-line
                # (byte just before offset is not a newline).
                f.seek(offset - 1)
                mid_line = f.read(1) != b"\n"
                f.seek(offset)
                if mid_line:
                    f.readline()
            for raw_line in f:
                line = raw_line.strip()
                # Fast substring skip: 95%+ of lines are plain dialogue.
                if not line.startswith(b"{") or b"tool_calls" not in line:
                    continue
                try:
                    d = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                    continue
                if d.get("type") == "assistant" and d.get("tool_calls"):
                    for tc in d.get("tool_calls", []):
                        if not isinstance(tc, dict):
                            continue
                        name = tc.get("name", "")
                        args = tc.get("arguments", "")
                        if isinstance(args, str):
                            try:
                                args = json.loads(args)
                            except json.JSONDecodeError:
                                continue
                        if name not in _GROK_WRITE_TOOLS:
                            continue
                        _resolve_grok_artifact_path(
                            _grok_tool_path(args),
                            session_dir,
                            since,
                            seen,
                            artifacts,
                            allowed_roots=allowed_roots,
                        )
    except OSError as e:
        logger.warning("Failed to read chat_history.jsonl: %s", e)

    if artifacts:
        logger.debug("Extracted %d grok artifacts: %s", len(artifacts), [n for n, _ in artifacts[:3]])
    return artifacts


def _scan_grok_session_artifacts(session_dir: str, since: float = 0.0) -> list:
    """Collect regular files written under session_dir during this turn.

    grok often creates pdf/docx via run_terminal_command, which never appears
    in write/edit tool_calls. Skip .grok / .gemini / .codex and other internal
    trees so bundled skill PDFs are not sent back.

    Bounded like the codex fallback: empty result if the walk exceeds
    2000 files, 200 directories, or 2 seconds; the abort is logged at
    WARNING level (limit kind + thresholds + observed counts, no file
    names) so a skipped turn of artifacts is never completely silent.
    Traversal is fd-anchored on POSIX
    (``O_DIRECTORY | O_NOFOLLOW`` + ``os.scandir(fd)`` + ``os.stat(dir_fd=)``)
    so a symlink swapped in mid-walk is refused; non-POSIX falls back to a
    path walk retaining ``path_is_under``.
    """
    if not since or not session_dir or not os.path.isdir(session_dir):
        return []

    # Callers may pass a symlink *alias* of the session dir (e.g. a worktree
    # path). The fd-anchored walk opens via O_NOFOLLOW and therefore refuses a
    # symlink root, while `_consider` compares realpaths. Normalize once at the
    # entry so both the comparison and the os.walk fallback operate on the real
    # directory: an alias must recover the same artifacts as the real path.
    sess_real = os.path.realpath(session_dir)
    session_dir = sess_real

    artifacts = []
    seen = set()
    cutoff = since - 2.0
    t_start = time.monotonic()
    file_count = 0
    dir_count = 0
    max_files = 2000
    max_dirs = 200
    max_scan_time = 2.0

    def _log_safe(s: str) -> str:
        return "".join(
            ch if (ord(ch) >= 0x20 and ord(ch) != 0x7F) else "?" for ch in s
        )

    def _abort(kind: str, limit, observed, dirpath: str):
        logger.warning(
            "Grok session artifact scan aborted: %s limit exceeded "
            "(limit=%s, observed=%s, session=%s, dir=%s); "
            "artifacts this turn are not collected",
            kind, limit, observed, _log_safe(session_dir), _log_safe(dirpath),
        )

    _FD_ANCHORED = (
        hasattr(os, "supports_dir_fd")
        and os.stat in os.supports_dir_fd
        and hasattr(os, "supports_fd")
        and os.scandir in os.supports_fd
        and hasattr(os, "O_DIRECTORY")
    )

    def _consider(name, full, st):
        """Append a fresh regular file candidate; return False on budget abort."""
        nonlocal file_count
        if stat.S_ISDIR(st.st_mode):
            return True
        if not stat.S_ISREG(st.st_mode):
            return True
        file_count += 1
        if file_count > max_files:
            return False
        if st.st_mtime < cutoff or st.st_nlink != 1:
            return True
        real = os.path.realpath(full)
        if not path_is_under(real, session_dir):
            return True
        if is_sensitive_artifact_path(real, session_dir):
            return True
        key = (os.path.basename(real), real)
        if key not in seen:
            seen.add(key)
            artifacts.append(key)
        return True

    if _FD_ANCHORED:
        try:
            root_fd = os.open(
                session_dir,
                os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
            )
        except OSError:
            return []
        owned = [root_fd]
        stack = [(root_fd, session_dir, True)]
        aborted = False
        try:
            while stack:
                dfd, dpath, is_root = stack.pop()
                if not is_root:
                    dir_count += 1
                    if dir_count > max_dirs:
                        _abort("directory-count", max_dirs, dir_count, dpath)
                        aborted = True
                        break
                    elapsed = time.monotonic() - t_start
                    if elapsed > max_scan_time:
                        _abort("scan-time", max_scan_time, elapsed, dpath)
                        aborted = True
                        break
                try:
                    with os.scandir(dfd) as it:
                        entries = list(it)
                except OSError:
                    continue  # unreadable subdir — skip, never escape the walker
                for entry in entries:
                    name = entry.name
                    if name in _GROK_SKIP_FILE_NAMES or name.startswith(".initialized."):
                        continue
                    try:
                        if entry.is_symlink():
                            continue
                        st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        if name.startswith(".") or name in _GROK_SKIP_DIR_NAMES:
                            continue
                        if is_root and name in _GROK_TOP_LEVEL_SKIP_DIR_NAMES:
                            continue
                        try:
                            child = os.open(
                                name,
                                os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
                                dir_fd=dfd,
                            )
                        except OSError:
                            continue
                        owned.append(child)
                        stack.append((child, os.path.join(dpath, name), False))
                        continue
                    full = os.path.join(dpath, name)
                    if not _consider(name, full, st):
                        _abort("file-count", max_files, file_count, dpath)
                        aborted = True
                        break
                if aborted:
                    break
        finally:
            for fd in owned:
                try:
                    os.close(fd)
                except OSError:
                    pass
        return [] if aborted else artifacts

    # Non-POSIX fallback: original os.walk path walk with path_is_under guard.
    for dirpath, dirnames, filenames in os.walk(session_dir, followlinks=False):
        dir_count += 1
        if dir_count > max_dirs:
            _abort("directory-count", max_dirs, dir_count, dirpath)
            return []
        elapsed = time.monotonic() - t_start
        if elapsed > max_scan_time:
            _abort("scan-time", max_scan_time, elapsed, dirpath)
            return []
        dirnames[:] = [d for d in dirnames if d not in _GROK_SKIP_DIR_NAMES]
        if dirpath == session_dir:
            dirnames[:] = [
                d for d in dirnames if d not in _GROK_TOP_LEVEL_SKIP_DIR_NAMES
            ]
        for fn in filenames:
            if fn in _GROK_SKIP_FILE_NAMES or fn.startswith(".initialized."):
                continue
            fp = os.path.join(dirpath, fn)
            try:
                if os.path.islink(fp) or not os.path.isfile(fp):
                    continue
                st = os.lstat(fp)
            except OSError:
                continue
            if not _consider(fn, fp, st):
                _abort("file-count", max_files, file_count, dirpath)
                return []
    return artifacts


def _merge_grok_artifacts(*groups) -> list:
    """Dedupe (name, path) tuples by realpath, preserve first-seen order."""
    merged = []
    seen = set()
    for group in groups:
        for item in group or []:
            if not isinstance(item, (tuple, list)) or len(item) != 2:
                continue
            name, path = item
            try:
                key = os.path.realpath(path)
            except OSError:
                key = path
            if key in seen:
                continue
            seen.add(key)
            merged.append((name, path))
    return merged


def _snapshot_grok_history_sizes(session_dir: str) -> dict:
    """Map chat_history.jsonl path -> current byte size (pre-child-run)."""
    sessions_root = os.path.join(session_dir, ".grok", "sessions")
    out: dict = {}
    if not os.path.isdir(sessions_root):
        return out
    try:
        for cwd_entry in os.scandir(sessions_root):
            if not cwd_entry.is_dir(follow_symlinks=False):
                continue
            for sess_entry in os.scandir(cwd_entry.path):
                if not sess_entry.is_dir(follow_symlinks=False):
                    continue
                hist = os.path.join(sess_entry.path, "chat_history.jsonl")
                try:
                    st = os.stat(hist, follow_symlinks=False)
                    if stat.S_ISREG(st.st_mode):
                        out[hist] = st.st_size
                except OSError:
                    continue
    except OSError:
        pass
    return out


def _resolve_add_dirs(raw_dirs) -> list[str]:
    """Validate prefs add_dirs via validate_add_dir, capped at MAX_ADD_DIRS."""
    validated: list[str] = []
    if not raw_dirs or isinstance(raw_dirs, (str, bytes)):
        return validated
    for d in list(raw_dirs)[:MAX_ADD_DIRS]:
        if not d:
            continue
        try:
            ok, resolved = validate_add_dir(d)
        except Exception as e:
            logger.warning("validate_add_dir failed for %s: %s", d, e)
            continue
        if ok and resolved:
            validated.append(resolved)
    return validated


def _parse_grok_output(
    stdout_text: str,
    session_dir: str,
    since: float = 0.0,
    history_offsets: dict | None = None,
    model: str = "",
    allowed_roots: list | None = None,
) -> RunResult:
    """Parse grok JSON output into a :class:`RunResult`.

    Handles both success JSON ({text, sessionId, ...}) and error JSON
    ({type: error, message: ...}). Falls back to plain text on parse failure.
    """
    if not stdout_text:
        return RunResult(text=EMPTY_REPLY, status=RunStatus.EMPTY, backend="grok")

    try:
        data = json.loads(stdout_text)
    except json.JSONDecodeError:
        cleaned = clean_output(stdout_text)
        if cleaned:
            cleaned = redact_sensitive_text(cleaned, session_dir=session_dir)
        return RunResult(
            text=cleaned or EMPTY_REPLY,
            status=RunStatus.OK if cleaned else RunStatus.EMPTY,
            backend="grok", raw_error=stdout_text if not cleaned else "",
        )

    if data.get("type") == "error":
        msg = data.get("message", "unknown grok error")
        logger.warning("grok error: %s", msg)
        return build_cli_error_result(msg, backend="grok", model=model)

    display = data.get("text", "")
    session_id = data.get("sessionId", "")

    artifacts = []
    if session_id:
        hist_dir = os.path.join(
            session_dir, ".grok", "sessions",
            urllib.parse.quote(session_dir, safe=""), session_id,
        )
        hist_path = os.path.join(hist_dir, "chat_history.jsonl")
        offset = (history_offsets or {}).get(hist_path, 0)
        artifacts = _extract_grok_artifacts(
            session_dir,
            session_id,
            since=since,
            start_offset=offset,
            allowed_roots=allowed_roots,
        )
    # Merge directory scan so pdf/docx created via shell still go back.
    artifacts = _merge_grok_artifacts(
        artifacts, _scan_grok_session_artifacts(session_dir, since)
    )

    # Strip file:/// links from display (in case grok emits them)
    display = re.sub(
        r"\[((?:[^\[\]]|\[[^\[\]]*\])+)\]\(file:///(?:[^()\s]|\([^()\s]*\))+\)",
        r"[\1]",
        display,
    )
    display = re.sub(
        r"\[([^\[\]]+)\]\(file:///[^)]+\)",
        r"[\1]",
        display,
    )

    cleaned = clean_output(display)
    if cleaned:
        cleaned = redact_sensitive_text(cleaned, session_dir=session_dir)
    return RunResult(
        text=cleaned or EMPTY_REPLY, artifacts=artifacts,
        status=RunStatus.OK if cleaned else RunStatus.EMPTY,
        backend="grok", model=model,
    )


# ---------------------------------------------------------------------------
# grok CLI execution
# ---------------------------------------------------------------------------

async def run_grok(prompt: str, timeout: int = None) -> RunResult:
    """Execute grok CLI for a given user message.

    Mirrors agy.run_agy() interface.
    Returns (cleaned_display_text, list_of_(name, abs_path)_artifacts).
    """
    if timeout is None:
        timeout = config.agy_timeout

    # 空 / 全空白 prompt：在任何 session/env/subprocess 副作用前拒绝，绝不启动进程。
    if not prompt or not prompt.strip():
        logger.warning("Empty/whitespace prompt rejected")
        return RunResult(
            text=format_error("空的消息", "这条消息是空的，请发送一段文字内容。"),
            status=RunStatus.ERROR, error_category=ErrorCategory.INPUT_INVALID,
            backend="grok",
        )

    # argv 单参数上限约 128KB（MAX_ARG_STRLEN），超长 prompt 直接拒绝，避免 E2BIG
    if len(prompt.encode("utf-8", errors="replace")) > _MAX_ARG_BYTES:
        logger.warning("Prompt too large for argv")
        return RunResult(
            text=format_error(
                "消息过长",
                f"这条消息太长了（超过 {_MAX_ARG_BYTES // 1024}KB），请精简或分段发送。",
            ),
            status=RunStatus.ERROR, error_category=ErrorCategory.INPUT_INVALID,
            backend="grok",
        )

    t0 = time.time()
    session_dir = ensure_grok_dir()
    grok_dir = os.path.join(session_dir, ".grok")
    # Record chat_history.jsonl sizes BEFORE the child appends this turn's
    # events so _extract_grok_artifacts can parse only the new tail.
    history_offsets = _snapshot_grok_history_sizes(session_dir)

    if not _grok_has_credentials():
        logger.warning(
            "grok credentials missing: no host auth.json and no XAI_API_KEY"
        )
        return build_cli_error_result(
            "Not signed in. To authenticate without a browser, run:\n"
            "  grok login --device-code",
            backend="grok",
        )

    # Audit logging
    logger.info("[AUDIT] prompt=%.200s", redact_sensitive_text(prompt, session_dir))
    if is_dangerous(prompt):
        logger.warning("[AUDIT] dangerous keyword in prompt")

    first = is_first_message(session_dir, backend="grok")

    # Safety: even if .initialized.grok exists, verify a real grok session
    # is on disk.  Sessions can be cleaned by TTL or expire on the grok side
    # while the flag remains, causing --continue to fail.
    if not first and not _has_grok_session(session_dir):
        logger.info(
            "grok session missing despite .initialized.grok, treating as first message"
        )
        first = True
    prefs = load_prefs()
    # Effective model name shown to the user if this turn hits a quota error.
    model_name = prefs.get("model", "")
    validated_add_dirs = _resolve_add_dirs(
        prefs.get("add_dirs") if isinstance(prefs, dict) else None
    )
    allowed_roots = [session_dir] + validated_add_dirs
    persona_content = _read_persona(session_dir)
    if isinstance(persona_content, str) and len(persona_content) > _MAX_PERSONA_CHARS:
        persona_content = persona_content[:_MAX_PERSONA_CHARS]
    safe_prompt = _sanitize_prompt_at_paths(prompt, session_dir)
    cmd = _build_grok_command(safe_prompt, prefs, first, persona_content)

    arg_sizes = [len(str(a).encode("utf-8", errors="replace")) for a in cmd]
    if any(sz > _MAX_ARG_BYTES for sz in arg_sizes) or (sum(sz + 1 for sz in arg_sizes) > _MAX_ARG_BYTES):
        logger.warning("grok argv too large (incl. --rules): total=%d", sum(arg_sizes))
        return RunResult(
            text=format_error(
                "消息过长",
                f"命令参数总长超限（超过 {_MAX_ARG_BYTES // 1024}KB，请精简消息或 `/persona` 内容后重试）。",
            ),
            status=RunStatus.ERROR, error_category=ErrorCategory.INPUT_INVALID,
            backend="grok",
        )

    if first:
        logger.info("First message, running: grok -p ...")
    else:
        logger.info("Continuing conversation, running: grok --continue -p ...")

    process = None
    pgid = None
    try:
        env = _apply_grok_runtime_env(sanitize_env(session_dir))
        env["PAGER"] = "cat"
        env["CI"] = "true"
        env["NONINTERACTIVE"] = "1"
        env["PYTHONUNBUFFERED"] = "1"

        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=session_dir,
            env=env,
            preexec_fn=os.setsid if hasattr(os, "setsid") else None,
        )
        pgid = _pgid_of(process)

        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            process.communicate(),
            timeout=float(timeout),
        )

        stdout_text = stdout_bytes.decode("utf-8", errors="replace").strip()
        stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()

        parsed = await asyncio.to_thread(
            _parse_grok_output,
            stdout_text,
            session_dir,
            t0,
            history_offsets,
            model_name,
            allowed_roots=allowed_roots,
        )
        display = parsed.text
        artifacts = list(parsed.artifacts)

        # Failure detection now uses parsed.status (structured), never text.
        failed = process.returncode != 0 or parsed.failed
        if process.returncode != 0:
            logger.warning(
                "grok exited with code %s: %.200s",
                process.returncode, stderr_text,
            )
            artifacts = []
            if not parsed.failed:
                raw_err = stderr_text or ("" if parsed.is_empty else parsed.text) or "process exited abnormally"
                parsed = build_cli_error_result(raw_err, backend="grok", model=model_name)
                display = parsed.text

        # Fallback: if --continue failed because no session was found,
        # retry once without --continue (fresh session).
        if failed and not first:
            raw_err_check = (stderr_text or (display if isinstance(display, str) else "") or "").lower()
            if "no session found" in raw_err_check:
                logger.warning(
                    "grok --continue failed (no session), retrying without --continue"
                )
                await terminate_process(process, graceful=False, pgid=pgid)
                clear_initialized(session_dir, backend="grok")
                retry_cmd = _build_grok_command(safe_prompt, prefs, True, persona_content)
                retry_process = None
                retry_pgid = None
                try:
                    retry_process = await asyncio.create_subprocess_exec(
                        *retry_cmd,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        cwd=session_dir,
                        env=env,
                        preexec_fn=os.setsid if hasattr(os, "setsid") else None,
                    )
                    retry_pgid = _pgid_of(retry_process)
                    try:
                        r_stdout, r_stderr = await asyncio.wait_for(
                            retry_process.communicate(),
                            timeout=float(timeout),
                        )
                    except asyncio.TimeoutError:
                        await terminate_process(retry_process, graceful=True, pgid=retry_pgid)
                        return build_timeout_result(timeout, backend="grok")
                    except (asyncio.CancelledError, Exception):
                        await terminate_process(retry_process, graceful=False, pgid=retry_pgid)
                        raise

                    r_stdout_text = r_stdout.decode("utf-8", errors="replace").strip()
                    r_stderr_text = r_stderr.decode("utf-8", errors="replace").strip()
                    r_parsed = await asyncio.to_thread(
                        _parse_grok_output,
                        r_stdout_text,
                        session_dir,
                        t0,
                        history_offsets,
                        model_name,
                        allowed_roots=allowed_roots,
                    )
                    r_display = r_parsed.text
                    r_artifacts = list(r_parsed.artifacts)
                    r_failed = retry_process.returncode != 0 or r_parsed.failed
                    if retry_process.returncode != 0:
                        logger.warning(
                            "grok retry exited with code %s: %.200s",
                            retry_process.returncode, r_stderr_text,
                        )
                        r_artifacts = []
                        if not r_parsed.failed:
                            raw_err = r_stderr_text or ("" if r_parsed.is_empty else r_parsed.text) or "process exited abnormally"
                            r_parsed = build_cli_error_result(raw_err, backend="grok", model=model_name)
                            r_display = r_parsed.text
                    if r_parsed.ok:
                        mark_initialized(session_dir, backend="grok")
                    elapsed = time.time() - t0
                    logger.info(
                        "grok retry done: elapsed=%.1fs artifacts=%d output=%d chars failed=%s",
                        elapsed, len(r_artifacts), len(r_display), r_failed,
                    )
                    return RunResult(
                        text=r_display, artifacts=r_artifacts,
                        status=r_parsed.status, error_category=r_parsed.error_category,
                        backend="grok", model=model_name, elapsed_s=elapsed,
                        continued=True,
                    )
                finally:
                    if retry_process is not None:
                        process = retry_process
                        pgid = retry_pgid
                        await terminate_process(
                            retry_process,
                            graceful=retry_process.returncode is None,
                            pgid=retry_pgid,
                        )

        # Only mark session initialized on a real successful reply
        # (never on 🔔 限流 / ❌ 错误气泡，即使 CLI 零退出)
        if first and parsed.ok and process.returncode == 0:
            mark_initialized(session_dir, backend="grok")

        elapsed = time.time() - t0
        logger.info(
            "grok done: elapsed=%.1fs artifacts=%d output=%d chars failed=%s",
            elapsed, len(artifacts), len(display), failed,
        )
        return RunResult(
            text=display, artifacts=artifacts,
            status=parsed.status, error_category=parsed.error_category,
            backend="grok", model=model_name, elapsed_s=elapsed,
            raw_error=parsed.raw_error, continued=not first,
        )

    except asyncio.TimeoutError:
        logger.warning("grok execution timed out after %ss", timeout)
        await terminate_process(process, graceful=True, pgid=pgid)
        return build_timeout_result(timeout, backend="grok")

    except asyncio.CancelledError:
        # 任务被取消（如重登录前排空）：必须杀掉子进程再传递取消
        await terminate_process(process, graceful=False, pgid=pgid)
        raise

    except FileNotFoundError as e:
        await terminate_process(process, graceful=False, pgid=pgid)
        if _is_cli_binary_missing(e, config.grok_binary_path):
            logger.error("CLI binary not found for %s: %s", "grok", e)
            return RunResult(
                text=format_cli_error("command not found", backend="grok"),
                status=RunStatus.ERROR, error_category=ErrorCategory.COMMAND_NOT_FOUND,
                backend="grok",
            )
        logger.exception("Unexpected error running grok: %s", e)
        return RunResult(
            text=format_error(
                "执行出错",
                "这次没处理好，请稍后再试；若一直失败，请到服务器检查登录态与配置。",
            ),
            status=RunStatus.ERROR, error_category=ErrorCategory.ENV_INIT,
            backend="grok",
        )

    except Exception as e:
        logger.exception("Unexpected error running grok: %s", e)
        await terminate_process(process, graceful=False, pgid=pgid)
        return RunResult(
            text=format_error(
                "执行出错",
                "这次没处理好，请稍后再试；若一直失败，请到服务器检查登录态与配置。",
            ),
            status=RunStatus.ERROR, error_category=ErrorCategory.ENV_INIT,
            backend="grok",
        )

    finally:
        if process is not None:
            await terminate_process(
                process,
                graceful=process.returncode is None,
                pgid=pgid,
            )
        # 子进程结束后立刻 harvest：CLI 可能刚用 rename 拆掉 symlink 刷新了
        # 凭证，普通文件一律回流 host（成功/非零退出/超时/取消均覆盖）
        _promote_session_auth(grok_dir)


async def _run_grok_subcommand(subcmd_args: list) -> RunResult:
    """Run a grok subcommand (e.g., 'models', 'agent') and return cleaned output.

    Timeout is fixed at 30 seconds.
    Uses per-user session isolation matching run_grok.
    """
    session_dir = ensure_grok_dir()
    grok_dir = os.path.join(session_dir, ".grok")
    cmd = [config.grok_binary_path] + subcmd_args
    process = None
    pgid = None
    try:
        env = _apply_grok_runtime_env(sanitize_env(session_dir))
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=session_dir,
            env=env,
            preexec_fn=os.setsid if hasattr(os, "setsid") else None,
        )
        pgid = _pgid_of(process)
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            process.communicate(), timeout=30.0
        )
        stdout_text = stdout_bytes.decode("utf-8", errors="replace").strip()
        stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()

        if process.returncode != 0:
            logger.warning("grok %s exited with code %s", " ".join(subcmd_args), process.returncode)
            raw = stdout_text or stderr_text or "终端指令执行失败"
            try:
                data = json.loads(stdout_text) if stdout_text else None
            except json.JSONDecodeError:
                data = None
            if isinstance(data, dict) and data.get("type") == "error":
                return build_cli_error_result(data.get("message") or raw, backend="grok")
            return build_cli_error_result(raw, backend="grok")

        cleaned = clean_output(stdout_text)
        if not cleaned:
            return RunResult(text=EMPTY_REPLY, status=RunStatus.EMPTY, backend="grok")
        cleaned = redact_sensitive_text(cleaned, session_dir=session_dir)
        return RunResult(text=cleaned, status=RunStatus.OK, backend="grok")

    except asyncio.TimeoutError:
        await terminate_process(process, graceful=True, pgid=pgid)
        return build_timeout_result(30, backend="grok")
    except asyncio.CancelledError:
        await terminate_process(process, graceful=False, pgid=pgid)
        raise
    except FileNotFoundError as e:
        await terminate_process(process, graceful=False, pgid=pgid)
        if _is_cli_binary_missing(e, config.grok_binary_path):
            logger.error("CLI binary not found for %s: %s", "grok", e)
            return RunResult(
                text=format_cli_error("command not found", backend="grok"),
                status=RunStatus.ERROR, error_category=ErrorCategory.COMMAND_NOT_FOUND,
                backend="grok",
            )
        logger.exception("Subcommand error: %s", e)
        return RunResult(
            text=format_error("执行出错", "命令执行失败，请稍后重试。"),
            status=RunStatus.ERROR, error_category=ErrorCategory.ENV_INIT,
            backend="grok",
        )
    except Exception as e:
        logger.exception("Subcommand error: %s", e)
        await terminate_process(process, graceful=False, pgid=pgid)
        return RunResult(
            text=format_error("执行出错", "命令执行失败，请稍后重试。"),
            status=RunStatus.ERROR, error_category=ErrorCategory.ENV_INIT,
            backend="grok",
        )

    finally:
        if process is not None:
            await terminate_process(
                process,
                graceful=process.returncode is None,
                pgid=pgid,
            )
        _promote_session_auth(grok_dir)


# ---------------------------------------------------------------------------
# Slash command support
# ---------------------------------------------------------------------------

def _parse_grok_models(output: str) -> list:
    """Parse grok models output into a list of model names.

    grok output format:
      Available models:
        * grok-4.5 (default)
        * grok-4.5-mini
    """
    models = []
    for line in output.split("\n"):
        line = line.strip()
        if line.startswith("* "):
            name = line[2:].split()[0].split("(")[0].strip()
            if name:
                models.append(name)
    return models


async def _cmd_model(args: str) -> str:
    """Handle /model <name>: validate against grok models list, then save."""
    name = args.strip()
    if not name:
        prefs = load_prefs()
        model_label = format_model_label(prefs.get("model", ""))
        return format_info(
            "当前模型",
            f"`{model_label}`\n\n用 `/models` 查看可用模型，`/model <名称>` 切换。",
        )

    sub = await _run_grok_subcommand(["models"])
    if not sub.ok:
        return format_error('无法获取模型列表')

    output = sub.text
    models = _parse_grok_models(output)
    if not models:
        # Fallback: treat non-empty lines as model names
        models = [line.strip() for line in output.split("\n") if line.strip()]

    # Exact match
    if name in models:
        _, embedded = parse_model_effort(name)
        if embedded:
            update_active_prefs(model=name, effort="")
        else:
            update_active_prefs(model=name)
        return format_ok('模型已切换', f'grok / `{format_model_label(name)}`', inline=True)

    # Prefix match
    prefix_matches = [m for m in models if m.startswith(name)]
    if prefix_matches:
        matched = prefix_matches[0]
        _, embedded = parse_model_effort(matched)
        if embedded:
            update_active_prefs(model=matched, effort="")
        else:
            update_active_prefs(model=matched)
        return format_ok('模型已切换', f'grok / `{format_model_label(matched)}`', inline=True)

    return format_error('模型不存在', f'`{format_model_label(name)}`')


def _cmd_help() -> str:
    """Build /help response for grok backend."""
    lines = [
        format_info('wechatbridge 支持指令 (grok)'),
        "",
        "**模型控制**",
        "- `/model <名称>` — 切换模型（用 `/models` 查看可用列表）",
        "- `/models` — 查看可用模型列表",
        "- `/backend <agy|grok|codex|dsh|pig>` — 切换助手引擎",
        "",
        "**对话控制**",
        "- `/clear` 或 `/new` — 重置对话（开始新会话）",
        "- `/planning` — 开启/关闭**规划模式**（先想清楚再动手，可带 on/off）",
        "",
        "**工具**",
        "- `/add-dir <路径>` — 添加工作目录（当前 grok 引擎暂不支持，仅记录；`clear` 清空，无参查看列表）",
        "- `/agents` — 查看可用助手",
        "",
        "**人格**",
        "- `/persona <内容>` — 设置你专属的人格文档（另有 show / clear / reset）",
        "",
        "**其他**",
        "- `/help` — 显示本帮助",
        "- `/version` — 查看版本与更新状态",
        "- `/status` — 查看当前引擎/模型/模式/队列状态",
    ]
    lines += [
        "",
        "提示：其他 `/` 指令会直接交给助手处理。",
    ]
    return "\n".join(lines)


async def handle_grok_slash_command(text: str) -> str | None:
    """Handle /-slash commands for grok backend.

    Returns str for A/B/C classes, None for D class (passthrough to run_grok).
    """
    parts = text.strip().split(maxsplit=1)
    cmd = parts[0].lower() if parts else text.lower()
    args = parts[1] if len(parts) > 1 else ""

    # --- B class: dangerous / rejected ---
    B_CMDS = frozenset({"/exit", "/quit", "/logout"})
    if cmd in B_CMDS:
        return format_error('该指令在微信端禁用')

    # --- C class: TUI panels (not supported on WeChat) ---
    C_CMDS = frozenset({
        "/config", "/settings", "/context", "/diff", "/artifact", "/tasks",
        "/hooks", "/keybindings", "/permissions", "/statusline",
        "/copy", "/open", "/rename", "/fork", "/branch", "/rewind", "/undo",
        "/resume", "/switch", "/conversation", "/title", "/feedback",
        "/usage", "/quota", "/credits", "/skills",
    })
    if cmd in C_CMDS:
        return format_warn('微信端不支持', f'`{cmd}`')

    # --- A class: implemented commands ---
    if cmd == "/help":
        return _cmd_help()

    if cmd in ("/clear", "/new"):
        session_dir = get_session_dir()
        clear_initialized(session_dir, backend="grok")
        prefs = load_prefs()
        if prefs.get("mode"):
            update_active_prefs(mode="")
        return format_ok('对话已重置')

    if cmd == "/planning":
        arg = args.strip().lower()
        prefs = load_prefs()
        if arg in ("off", "0", "false", "no", "normal", "default", "reset", "clear", "agent") or (not arg and prefs.get("mode") == "plan"):
            update_active_prefs(mode="")
            return format_switch_ok('已退出规划模式', 'grok', format_model_label(prefs.get('model', '')))
        update_active_prefs(mode="plan")
        return format_switch_ok('已开启规划模式', 'grok', format_model_label(prefs.get('model', '')))

    if cmd == "/model":
        return await _cmd_model(args)

    if cmd == "/add-dir":
        path = args.strip()
        prefs = load_prefs()
        if not path:
            dirs = prefs.get("add_dirs", []) or []
            if dirs:
                listing = "\n".join(f"- `{d}`" for d in dirs)
                return (
                    format_info('当前工作目录', f'{listing}\n\n`/add-dir <路径>` 添加，`/add-dir clear` 清空。')
                )
            return format_info('/add-dir 用法', '`/add-dir <路径>` 添加工作目录，`/add-dir clear` 清空。')
        if path.lower() == "clear":
            prefs["add_dirs"] = []
            save_prefs(prefs)
            return format_ok('已清空工作目录')
        ok, result = validate_add_dir(path)
        if not ok:
            return format_error('目录不允许', result)
        resolved = result
        dirs = prefs.get("add_dirs", [])
        if resolved not in dirs:
            if len(dirs) >= MAX_ADD_DIRS:
                return format_error(f"附加目录数量已达上限 ({MAX_ADD_DIRS})")
            dirs.append(resolved)
            prefs["add_dirs"] = dirs
            save_prefs(prefs)
        return (
            format_ok('已记录工作目录', f'```\n{resolved}\n```\n\n当前引擎暂不支持额外工作目录，路径已记下备用。')
        )

    if cmd == "/agents":
        return (await _run_grok_subcommand(["agent"])).text

    if cmd == "/models":
        sub = await _run_grok_subcommand(["models"])
        if not sub.ok:
            return sub.text
        models = _parse_grok_models(sub.text)
        if models:
            listing = "\n".join(f"- `{format_model_label(m)}`" for m in models)
            return format_info('grok 可用模型', f'{listing}\n\n用 `/model <名称>` 切换（支持前缀匹配）。')
        return format_info('grok 可用模型', '未能从输出中解析出可用模型列表，请在服务器运行 `grok models` 查看。')

    if cmd == "/persona":
        return handle_grok_persona(args)

    # --- MCP & Subagent ---
    if cmd == "/mcp":
        if not config.enable_mcp:
            return format_info('该功能已禁用')
        return (
            format_info('扩展工具说明', '可以直接用自然语言让助手调用已配置的扩展工具。\n\n示例：\n> 用 codegraph 的 search 搜一下 router\n> 帮我查一下这个项目里 xxx 怎么实现的')
        )

    # /agent 已上移到 main.py 统一处理（必须经过危险确认门，不能再绕过）

    # --- D class: passthrough to grok (return None so caller runs run_grok) ---
    return None
