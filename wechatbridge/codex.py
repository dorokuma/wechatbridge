"""codex (OpenAI Codex CLI) runner with per-user session isolation.

Mirrors grok.py's interface: run_codex(), handle_codex_slash_command(),
ensure_codex_dir(), get_session_dir() — all imported from runner_common.

codex headless entry point: `codex exec --json` emits a JSONL event stream and
`codex exec resume <thread_id> <prompt>` resumes an explicit session (the thread
id is the rollout uuid written under $CODEX_HOME/sessions/YYYY/MM/DD/).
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
import uuid

from .config import config
from .security import _write_persona_atomic, redact_sensitive_text
from .runner_common import (
    get_session_dir, ensure_session_dir, is_first_message, mark_initialized, clear_initialized,
    clean_output, load_prefs, save_prefs, is_dangerous, parse_model_effort,
    sanitize_env, terminate_process, update_active_prefs,
    format_error, format_cli_error, format_timeout_error, format_model_label, EMPTY_REPLY, validate_add_dir, path_is_under,
    build_cli_error_result, build_timeout_result, _classify_cli_error,
    format_ok, format_warn, format_info, format_switch_ok,
    MAX_ADD_DIRS, is_sensitive_artifact_path, _sanitize_prompt_at_paths,
    collect_session_fallback_artifacts, merge_artifact_groups,
    _is_cli_binary_missing,
)
from .runner_common import _snapshot_regular_files as _rc_snapshot_regular_files
from .result import ErrorCategory, RunResult, RunStatus, status_for_category

logger = logging.getLogger("codex_runner")

# execve 单参数上限（Linux MAX_ARG_STRLEN = 128KB），留安全余量
_MAX_ARG_BYTES = 120 * 1024

# 续轮失败降级重试：仅当错误是明确的 resume / session 不存在语义才触发，
# 绝对不能包含裸 `missing`（会误伤 missing credentials / missing model 等）
# 或裸 `not found`（会误伤 file not found 等）。每条都是精确短语，由
# _is_resume_session_lost() 辅助函数逐一判定，不靠一个宽泛 OR 正则。
# 注意：不对完整 stdout JSONL 文本做正则（见 _extract_codex_error_messages）。
_RESUME_SESSION_NOT_FOUND_RES: tuple = (
    re.compile(r"\bsession not found\b", re.IGNORECASE),
    re.compile(r"\bconversation not found\b", re.IGNORECASE),
    re.compile(r"\bno such session\b", re.IGNORECASE),
    re.compile(r"\bunknown session\b", re.IGNORECASE),
    re.compile(r"\bmissing session\b", re.IGNORECASE),
    # 真实 Codex 文案（codex-rs 源码确证）：
    # - codex-rs/thread-store/src/local/read_thread.rs:
    #       "no rollout found for thread id {thread_id}"
    #   codex-rs/app-server/.../thread_processor.rs:
    #       "no rollout found for conversation id {conversation_id}"
    # - codex-rs/thread-store/src/local/update_thread_metadata.rs:
    #       "thread not found: {thread_id}"
    # 均为精确短语、低误判：不含裸 `missing` / 裸 `not found`，
    # 普通 turn error（rate limit / network / model / missing credentials /
    # file not found / permission denied）不会命中。
    re.compile(r"\bno rollout found\b", re.IGNORECASE),
    # 归档线程恢复路径（codex-rs/.../unarchive_thread.rs）：
    # "no archived rollout found for thread id {thread_id}" —— 明确说明该
    # thread 已无可恢复的 rollout，可降级为首次重试。注意：仅此精确短语；
    # `thread ... is archived` 不在此列（归档线程仍可用 `codex unarchive`
    # 恢复，不属于"无法恢复"，不得误判为会话丢失）。
    re.compile(r"\bno archived rollout found\b", re.IGNORECASE),
    re.compile(r"\bthread not found\b", re.IGNORECASE),
)


def _is_resume_session_lost(err_text: str) -> bool:
    """判定续轮失败是否源于明确的 session 不存在语义（应降级为首次重试）。

    只匹配精确短语：``session not found``、``conversation not found``、
    ``no such session``、``unknown session``、``missing session``，以及真实
    Codex 文案 ``no rollout found``（thread / conversation id）、
    ``no archived rollout found``、``thread not found``。
    不对 ``missing credentials`` / ``missing model`` / ``file not found`` /
    ``rate limit`` / ``network error`` / ``permission denied`` / ``thread ...
    is archived``（可 unarchive 恢复）触发——因此绝不使用裸 ``missing`` 或
    裸 ``not found`` 的宽正则。

    err_text 通常来自 ``_extract_codex_error_messages(stdout_text)`` 与
    stderr 的合并（结构化错误优先，避免把正常的 thread.started / 限流 /
    网络 / 模型错误误判为 resume 失败）。
    """
    if not err_text:
        return False
    text = err_text.lower()
    return any(rx.search(text) for rx in _RESUME_SESSION_NOT_FOUND_RES)

# 文件名含 thread_id 的 rollout（含压缩版 .jsonl.zst，feature 默认关闭但需前向兼容）
_ROLLOUT_RE = re.compile(r"^rollout-.*\.jsonl(\.zst)?$")


# ---------------------------------------------------------------------------
# Per-user .codex directory setup
# ---------------------------------------------------------------------------

def _host_codex_dir() -> str:
    """Host-level ~/.codex (bridge process home), not the per-user session HOME.

    The real credentials live on the machine (admin runs `codex login
    --with-api-key`), and each session links to them so refreshes propagate.
    """
    host_home = os.environ.get("WECHATBRIDGE_HOST_HOME") or os.path.expanduser("~")
    return os.path.join(host_home, ".codex")


def _session_auth_is_regular(path: str) -> bool:
    """True if path exists as a regular file (lstat, no symlink follow)."""
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


_CODEX_AUTH_FIELDS = frozenset({
    "openai_api_key", "codex_api_key", "api_key", "apikey",
    "access_token", "refresh_token", "id_token", "token", "key",
})


def _has_valid_codex_auth_fields(obj, *, depth: int = 0) -> bool:
    """True iff *obj* is a JSON dict containing at least one non-empty credential string."""
    if depth > 4 or not isinstance(obj, dict) or not obj:
        return False
    for k, v in obj.items():
        if isinstance(v, str) and v.strip() and str(k).strip().lower() in _CODEX_AUTH_FIELDS:
            return True
        if isinstance(v, dict) and _has_valid_codex_auth_fields(v, depth=depth + 1):
            return True
    return False


def _validate_codex_auth_file(path: str) -> bool:
    """Read and validate a candidate codex auth.json before promoting to host."""
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > 1024 * 1024:
            return False
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return False
    return _has_valid_codex_auth_fields(data)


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


def _promote_session_auth(codex_dir: str) -> bool:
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
    dest = os.path.join(codex_dir, "auth.json")
    if not _session_auth_is_regular(dest):
        return True
    host = os.path.join(_host_codex_dir(), "auth.json")
    host_dir = os.path.dirname(host)
    try:
        if not os.path.isdir(host_dir):
            os.makedirs(host_dir, mode=0o700, exist_ok=True)
    except OSError as e:
        logger.error("Cannot create host codex dir %s: %s", host_dir, e)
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
    if not _validate_codex_auth_file(dest):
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


def _sync_codex_auth(codex_dir: str) -> bool:
    """Make session .codex/auth.json track the host login credentials.

    CLI refresh writes $CODEX_HOME/auth.json via temp-file + rename; the
    rename replaces a session symlink with a regular file, so refreshed
    credentials (incl. the rotated refresh token) land only in the session
    while host keeps the old, already-revoked ones. A regular session
    auth.json is therefore always treated as newer credentials: promote it
    back to host atomically, then re-link the session to the host file. On
    promote failure the session file is never unlinked. Falls back to copy2
    if symlink is not possible.
    Returns True if credentials are available for the child process.
    """
    auth_src = os.path.join(_host_codex_dir(), "auth.json")
    auth_dst = os.path.join(codex_dir, "auth.json")

    # 普通文件 = CLI rename 拆掉 symlink 后留下的更新凭证，先回流 host
    if _session_auth_is_regular(auth_dst):
        if not _promote_session_auth(codex_dir):
            # promote 失败：session 文件是唯一的新凭证，绝不 unlink
            return os.path.isfile(auth_dst)

    if not os.path.isfile(auth_src):
        logger.warning("Host codex auth missing: %s", auth_src)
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
        logger.warning("Failed to sync auth.json into %s: %s", codex_dir, e)
        return False


def ensure_codex_dir() -> str:
    """Ensure per-user .codex directory with auth credentials.

    Creates session/.codex/ for codex config and conversations (CODEX_HOME
    defaults to $HOME/.codex, and HOME points at session_dir when running).
    Always syncs host auth.json (symlink preferred).
    Returns session_dir path (used as HOME when running codex).
    """
    session_dir = ensure_session_dir()
    codex_dir = os.path.join(session_dir, ".codex")
    os.makedirs(codex_dir, exist_ok=True)
    try:
        os.chmod(codex_dir, 0o700)
    except OSError:
        pass

    _sync_codex_auth(codex_dir)

    return session_dir


# ---------------------------------------------------------------------------
# thread_id persistence (codex resume needs an explicit id)
# ---------------------------------------------------------------------------

def _codex_thread_id_path(session_dir: str) -> str:
    return os.path.join(session_dir, ".codex_thread_id")


def _read_codex_thread_id(session_dir: str) -> str:
    """Read persisted thread_id for resume; '' if none/invalid.

    严格校验规范 UUID 字符串（小写、8-4-4-4-12 形式）。空白 / 非法 /
    超长 / 换行污染一律返回 ''，调用方按首轮处理（无效状态等价于无会话）。
    """
    path = _codex_thread_id_path(session_dir)
    if not os.path.isfile(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read().strip()
    except OSError:
        return ""
    # 长度保护：规范 UUID 字符串固定 36 字符；超长（含拼接污染）直接拒绝。
    # 换行/回车污染（多行注入）同样拒绝。
    if not raw or len(raw) > 36 or "\n" in raw or "\r" in raw:
        return ""
    try:
        u = uuid.UUID(raw)
    except (ValueError, AttributeError, TypeError):
        return ""
    # 要求规范字符串（小写 hyphenated），拒绝无连字符 / 大括号 / 大写等变形，
    # 避免把任意 32 位十六进制串当成合法 thread_id 误续轮。
    if str(u) != raw:
        return ""
    return raw


def _write_codex_thread_id(session_dir: str, thread_id: str) -> None:
    try:
        with open(_codex_thread_id_path(session_dir), "w", encoding="utf-8") as f:
            f.write(thread_id)
    except OSError as e:
        logger.warning("Failed to write codex thread_id for %s: %s", session_dir, e)


def _delete_codex_thread_id(session_dir: str) -> None:
    path = _codex_thread_id_path(session_dir)
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError as e:
        logger.warning("Failed to delete codex thread_id for %s: %s", session_dir, e)


def _has_codex_session(session_dir: str, thread_id: str) -> bool:
    """Pre-check before resume: a rollout file containing thread_id exists.

    codex stores sessions under .codex/sessions/YYYY/MM/DD/rollout-<ts>-<uuid>.jsonl
    where <uuid> == thread_id. Traverse the date buckets and look for a rollout
    file whose name contains the thread_id.
    """
    if not thread_id:
        return False
    sessions_root = os.path.join(session_dir, ".codex", "sessions")
    if not os.path.isdir(sessions_root):
        return False
    try:
        for year in os.listdir(sessions_root):
            yp = os.path.join(sessions_root, year)
            if not os.path.isdir(yp):
                continue
            for month in os.listdir(yp):
                mp = os.path.join(yp, month)
                if not os.path.isdir(mp):
                    continue
                for day in os.listdir(mp):
                    dp = os.path.join(mp, day)
                    if not os.path.isdir(dp):
                        continue
                    for fn in os.listdir(dp):
                        if _ROLLOUT_RE.match(fn) and thread_id in fn:
                            return True
    except OSError:
        return False
    return False


# ---------------------------------------------------------------------------
# Persona persistence (via AGENTS.md — codex auto-reads it from cwd)
# ---------------------------------------------------------------------------

def _persona_path(session_dir: str) -> str:
    # codex 的 core AGENTS.md 发现机制从 cwd 向上查找 AGENTS.md，
    # 子进程 cwd=session_dir，所以直接写在 session_dir/AGENTS.md 即可被读取。
    return os.path.join(session_dir, "AGENTS.md")


def _read_persona(session_dir: str) -> str:
    """Read persona content (AGENTS.md). Returns empty string if none."""
    path = _persona_path(session_dir)
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return f.read().strip()
        except OSError:
            return ""
    return ""


def handle_codex_persona(args: str) -> str:
    """Handle /persona command for codex backend.

    Stores persona text in AGENTS.md, which codex auto-reads each exec.
    Subcommands: set <content>, show, clear, reset (same as clear).
    """
    # 用户可能在首次对话前就设人格，确保会话目录存在
    session_dir = ensure_session_dir()
    persona_path = _persona_path(session_dir)

    parts = args.strip().split(maxsplit=1)
    subcmd = parts[0].lower() if parts else ""
    rest = parts[1] if len(parts) > 1 else ""

    # set or implicit content
    if subcmd == "set" and rest:
        try:
            _write_persona_atomic(persona_path, rest.encode("utf-8"))
            return format_ok('人格文档已更新')
        except OSError as e:
            logger.error("Failed to write persona: %s", e)
            return format_error('写入人格文档失败')
    elif subcmd and subcmd not in ("show", "clear", "reset", "set"):
        try:
            _write_persona_atomic(persona_path, args.strip().encode("utf-8"))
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

    # reset (codex has no global default persona; same as clear)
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

def _build_codex_command(prompt: str, prefs: dict, first: bool, thread_id: str = "") -> list:
    """Build codex exec argv list. Pure function — does not execute.

    Flag mapping (grok -> codex):
      --always-approve (exec already auto-approves) -> --dangerously-bypass-approvals-and-sandbox
      --reasoning-effort                         -> -c model_reasoning_effort=<effort>
      --mode plan                                -> --sandbox read-only (approx; not full plan mode)
      -m                                         -> -m
      --continue (implicit)                      -> resume <thread_id> subcommand
      --rules (grok)                            -> AGENTS.md file (auto-read from cwd)

    Note: codex reads persona via AGENTS.md from cwd, so no argv flag is needed.
    """
    cmd = [config.codex_binary_path, "exec", "--json", "--skip-git-repo-check"]

    mode = prefs.get("mode", "")
    if mode == "plan":
        # 近似 plan mode：只读沙箱（不能写文件/跑命令），文档注明不完全等同
        # 真实 clap 枚举是 kebab-case：read-only（不是 readonly）。
        cmd += ["--sandbox", "read-only"]
    else:
        cmd += ["--dangerously-bypass-approvals-and-sandbox"]

    model = prefs.get("model", "")
    effort = prefs.get("effort", "")
    if model:
        base_model, embedded_effort = parse_model_effort(model)
        if embedded_effort and effort:
            cmd += ["-m", base_model, "-c", f"model_reasoning_effort={effort}"]
        elif embedded_effort:
            cmd += ["-m", model]
        else:
            cmd += ["-m", model]
            if effort:
                cmd += ["-c", f"model_reasoning_effort={effort}"]
    elif effort:
        cmd += ["-c", f"model_reasoning_effort={effort}"]

    # add_dirs -> each --add-dir (codex 原生支持，比 grok 的"仅记录"强)
    # add_dirs 已由 _resolve_add_dirs 通过 validate_add_dir 规范化
    for d in prefs.get("add_dirs", []) or []:
        if d:
            cmd += ["--add-dir", d]

    # Session continuation: resume is a subcommand, options must precede it.
    # "--" before the prompt keeps messages that start with '-' (e.g. "--help")
    # from being parsed as CLI options.
    if not first:
        cmd += ["resume", thread_id, "--", prompt]
    else:
        cmd += ["--", prompt]
    return cmd


# ---------------------------------------------------------------------------
# Output parser (pure function for testability)
# ---------------------------------------------------------------------------

def _collect_codex_artifact(
    path: str,
    session_dir: str,
    since: float,
    seen: set,
    artifacts: list,
    allowed_roots: list | None = None,
) -> None:
    """Resolve a file_change path to an absolute one and append if inside allowed roots & fresh."""
    if not path:
        return
    if not os.path.isabs(path):
        path = os.path.join(session_dir, path)
    try:
        path = os.path.realpath(path)
    except (OSError, ValueError):
        return
    roots = [r for r in ([session_dir] + list(allowed_roots or [])) if r]
    if roots and not any(path_is_under(path, r) for r in roots):
        return
    if is_sensitive_artifact_path(path, session_dir):
        return
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return  # 文件已不存在，无需回传
    # 只收录本轮运行期间新写/修改的文件
    if since and mtime < since - 2.0:
        return
    name = os.path.basename(path)
    key = (name, path)
    if key not in seen:
        seen.add(key)
        artifacts.append(key)


def _resolve_add_dirs(raw_dirs: list, session_dir: str) -> list:
    """Validate add_dirs via validate_add_dir for command building + fallback scan.

    Calls validate_add_dir once per directory to get resolved realpaths.
    Ensures consistency between the --add-dir flags passed to Codex and the
    allowed roots used by the artifact fallback scan.
    """
    validated = []
    for d in (raw_dirs or [])[:MAX_ADD_DIRS]:
        if not d:
            continue
        try:
            ok, result = validate_add_dir(d)
        except Exception as e:
            logger.warning("validate_add_dir failed for %s: %s", d, e)
            continue
        if ok and result:
            validated.append(result)
    return validated


def _snapshot_regular_files(roots: list) -> dict:
    """Thin wrapper kept for backwards compatibility; shared impl in runner_common."""
    return _rc_snapshot_regular_files(roots)


def _parse_codex_output_ex(
    stdout_text: str,
    session_dir: str,
    since: float = 0.0,
    model: str = "",
    allowed_roots: list | None = None,
) -> tuple[str, list, str, bool, bool, ErrorCategory]:
    """Parse codex JSONL into (display, artifacts, thread_id, parse_failed, is_empty, error_category).

    stdout is a JSONL stream (not a single JSON). Events:
      thread.started{thread_id}            -> capture thread_id (caller persists)
      item.completed agent_message{text}   -> final reply (last one wins)
      item.completed file_change{changes}  -> artifacts (add/update paths only);\n                                      a file_change with status=="failed" is\n                                      NOT collected (failed writes must not be\n                                      returned as artifacts); missing status =\n                                      legacy/compatible event, still collected
      turn.failed{error} / error{message}  -> format_cli_error 且置 parse_failed=True
    Non-JSON lines are skipped; if nothing parses, fall back to plain text.

    ``parse_failed`` is a *structured* failure flag: it is set True ONLY when a
    ``turn.failed`` / ``error`` event is seen in the stream. It is NOT derived
    from whether ``display`` happens to start with ``❌`` — a normal agent reply
    may legitimately begin with that emoji, and must still be treated as a
    success (and have its thread_id persisted). Callers use ``parse_failed``
    (combined with a non-zero exit code) to decide success vs. failure.
    """
    if not stdout_text:
        return EMPTY_REPLY, [], "", False, True, ErrorCategory.NONE

    agent_texts: list = []
    artifacts: list = []
    seen: set = set()
    thread_id = ""
    display = ""
    # parse_failed: 仅由结构化错误事件（turn.failed / error）置位。
    # 不要用 display 是否以 ❌ 开头判断——正常 agent 回复也可能以 ❌ 开头，
    # 那种必须视为成功并落盘 thread_id。parse_failed 只代表"stdout 含结构化错误"。
    parse_failed = False
    parsed_any = False
    classified_error: ErrorCategory = ErrorCategory.NONE

    for raw in stdout_text.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
            parsed_any = True
        except json.JSONDecodeError:
            continue
        if not isinstance(d, dict):
            continue

        t = d.get("type")
        if t == "thread.started":
            tid = d.get("thread_id") or ""
            if tid:
                thread_id = tid
        elif t == "item.completed":
            item = d.get("item") or {}
            it = item.get("type")
            if it == "agent_message":
                txt = item.get("text", "")
                if txt:
                    agent_texts.append(txt)
            elif it == "file_change":
                # 真实 FileChangeItem 带 status（in_progress/completed/failed）。
                # 失败的 file_change 不得作为 artifact 收集（其 changes 里的
                # add/update 文件不应回传）。缺 status 的旧/兼容事件保持现有
                # 兼容行为（照常收集），不要一律拒绝。
                if item.get("status") == "failed":
                    continue
                for ch in item.get("changes", []) or []:
                    if isinstance(ch, dict) and ch.get("kind") in ("add", "update"):
                        _collect_codex_artifact(
                            ch.get("path", ""),
                            session_dir,
                            since,
                            seen,
                            artifacts,
                            allowed_roots=allowed_roots,
                        )
        elif t == "turn.failed":
            err = d.get("error") or {}
            msg = err.get("message", "") if isinstance(err, dict) else str(err)
            display = format_cli_error(msg, backend="codex", model=model)
            parse_failed = True
            classified_error = _classify_cli_error(msg, backend="codex")
        elif t == "error":
            msg = d.get("message", "")
            display = format_cli_error(msg, backend="codex", model=model)
            parse_failed = True
            classified_error = _classify_cli_error(msg, backend="codex")

    # 全部非 JSON（或空）：回退为纯文本
    if not parsed_any:
        cleaned = clean_output(stdout_text)
        if cleaned:
            cleaned = redact_sensitive_text(cleaned, session_dir=session_dir)
        return cleaned or EMPTY_REPLY, [], "", False, not bool(cleaned), ErrorCategory.NONE

    if parse_failed:
        return display, [], thread_id, True, False, classified_error

    last = agent_texts[-1] if agent_texts else ""
    if not last:
        return EMPTY_REPLY, artifacts, thread_id, False, True, ErrorCategory.NONE

    # 去掉文件里的 file:/// 链接（避免把内部路径直出给微信用户）
    last = re.sub(
        r"\[((?:[^\[\]]|\[[^\[\]]*\])+)\]\(file:///(?:[^()\s]|\([^()\s]*\))+\)",
        r"[\1]",
        last,
    )
    last = re.sub(
        r"\[([^\[\]]+)\]\(file:///[^)]+\)",
        r"[\1]",
        last,
    )
    cleaned = clean_output(last)
    if cleaned:
        cleaned = redact_sensitive_text(cleaned, session_dir=session_dir)
    return cleaned or EMPTY_REPLY, artifacts, thread_id, False, not bool(cleaned), ErrorCategory.NONE


def _parse_codex_output(
    stdout_text: str,
    session_dir: str,
    since: float = 0.0,
    model: str = "",
    allowed_roots: list | None = None,
) -> tuple[str, list, str, bool]:
    """Backwards-compatible 4-tuple view of :func:`_parse_codex_output_ex`.

    Kept as the public signature so existing tests can import/patch it.
    Production ``run_codex`` calls ``_parse_codex_output_ex`` directly to read
    structured ``is_empty`` / ``error_category``.
    """
    display, artifacts, thread_id, parse_failed, _is_empty, _cat = _parse_codex_output_ex(
        stdout_text, session_dir, since, model, allowed_roots=allowed_roots
    )
    return display, artifacts, thread_id, parse_failed


def _extract_codex_error_messages(stdout_text: str) -> list:
    """从 JSONL stdout 抽取结构化错误消息，供 resume 失败判定使用。

    只取 error.message 与 turn.failed.error.message（error 可能是对象含
    message，也可能是字符串）。**不对完整 stdout 文本做正则**——否则正常的
    thread.started 或 rate limit / network / model 错误会被误匹配为 resume 失败。
    返回字符串列表（已过滤空值）。
    """
    msgs: list = []
    if not stdout_text:
        return msgs
    for raw in stdout_text.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(d, dict):
            continue
        t = d.get("type")
        if t == "turn.failed":
            err = d.get("error") or {}
            msg = err.get("message", "") if isinstance(err, dict) else str(err)
            if msg:
                msgs.append(msg)
        elif t == "error":
            msg = d.get("message", "")
            if isinstance(msg, str) and msg:
                msgs.append(msg)
    return msgs


# ---------------------------------------------------------------------------
# codex CLI execution
# ---------------------------------------------------------------------------


def _collect_fallback_artifacts(session_dir: str, snapshot_before: dict, t0: float) -> list:
    """Scan session_dir for files created or overwritten during this turn.

    Thin wrapper over ``runner_common.collect_session_fallback_artifacts``
    (no extension whitelist — codex collects all new/modified files; every
    send-side filter still applies). Scans only session_dir (never add_dirs).
    """
    return collect_session_fallback_artifacts(session_dir, snapshot_before, t0)


def _merge_codex_artifacts(*groups) -> list:
    """Thin wrapper kept for backwards compatibility; shared impl in runner_common."""
    return merge_artifact_groups(*groups)

async def run_codex(prompt: str, timeout: int = None) -> RunResult:
    """Execute codex CLI for a given user message.

    Mirrors run_grok() interface.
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
            backend="codex",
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
            backend="codex",
        )

    t0 = time.time()
    session_dir = ensure_codex_dir()
    codex_dir = os.path.join(session_dir, ".codex")

    # Audit logging
    logger.info("[AUDIT] prompt=%.200s", redact_sensitive_text(prompt, session_dir))
    if is_dangerous(prompt):
        logger.warning("[AUDIT] dangerous keyword in prompt")

    first = is_first_message(session_dir, backend="codex")

    # 防线一（预检）：续轮前检查 thread_id 文件 + 对应 rollout 存在；
    # 找不到按首轮处理（与 grok 的 _has_grok_session 对齐）。
    thread_id = ""
    if not first:
        thread_id = _read_codex_thread_id(session_dir)
        if not thread_id or not _has_codex_session(session_dir, thread_id):
            logger.info(
                "codex session missing despite .initialized.codex, treating as first message"
            )
            first = True

    prefs = load_prefs()
    # Effective model name shown to the user if this turn hits a quota error.
    # Kept as a plain string; quota cards sanitize it via prefs, including
    # best-effort session credential scanning / session-directory resolution
    # I/O (first access may initialize the workspace dir / marker).
    model_name = prefs.get("model", "")
    # 验证并规范化 add_dirs，确保命令构建与 fallback 扫描使用同一批目录
    validated_add_dirs = _resolve_add_dirs(prefs.get("add_dirs"), session_dir)
    prefs["add_dirs"] = validated_add_dirs
    safe_prompt = _sanitize_prompt_at_paths(prompt, session_dir, extra_roots=validated_add_dirs)
    # persona 经 AGENTS.md 由 codex 自动读取，这里无需注入 argv
    cmd = _build_codex_command(safe_prompt, prefs, first, thread_id)

    # 执行前快照现有文件，用于 shell 产物 fallback 扫描（仅 session_dir）
    snapshot_before = await asyncio.to_thread(_snapshot_regular_files, [session_dir])

    if first:
        logger.info("First message, running: codex exec ...")
    else:
        logger.info("Continuing conversation, running: codex exec resume ...")

    process = None
    pgid = None
    try:
        env = sanitize_env(session_dir)
        # 显式覆盖服务环境的全局 CODEX_HOME：codex 默认把会话/日志/缓存写进
        # $CODEX_HOME（指向宿主 ~/.codex），这里强制指向本会话私有的
        # session_dir/.codex，确保每用户会话隔离，不串到全局目录。
        # sanitize_env 不会清除 CODEX_HOME（非敏感名），故必须显式覆盖一次；
        # 下方 retry 复用同一个 env 字典，覆盖同样生效。
        env["CODEX_HOME"] = os.path.join(session_dir, ".codex")
        env["PAGER"] = "cat"
        env["CI"] = "true"
        env["NONINTERACTIVE"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        # sanitize_env 会洗掉 CODEX_API_KEY（_is_sensitive_env_name：*_KEY），
        # 若 bridge 进程本身持有该 env，则显式回注，支持 env 认证方式。
        raw_key = os.environ.get("CODEX_API_KEY")
        if raw_key:
            env["CODEX_API_KEY"] = raw_key

        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.DEVNULL,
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

        display, artifacts, parsed_thread_id, parse_failed, parsed_empty, parsed_cat = await asyncio.to_thread(
            _parse_codex_output_ex, stdout_text, session_dir, t0, model_name, validated_add_dirs
        )
        if parse_failed and process.returncode == 0:
            logger.warning(
                "codex reported structured error (rc=0): %s",
                clean_output(display or stderr_text)[:500],
            )

        # 失败判定：非零退出一律视为失败（与 grok 行为对齐）；
        # 零退出但 stdout 含结构化错误事件（turn.failed / error）也算失败。
        # 注意：不再用 display 是否以 ❌ 开头来判定失败——正常 agent 回复也可能
        # 以 ❌ 开头，那种必须视为成功并落盘 thread_id（见 parse_failed 标志）。
        failed = process.returncode != 0 or parse_failed
        if process.returncode != 0:
            logger.warning(
                "codex exited with code %s: %.200s",
                process.returncode, stderr_text,
            )
            artifacts = []
            # 结构化错误（parse_failed 由 turn.failed/error 置位）已有格式化
            # display；仅当非结构化非零退出才用 stderr 兜底格式化。
            if not parse_failed:
                raw_err = stderr_text or ("" if parsed_empty else display) or "process exited abnormally"
                built = build_cli_error_result(raw_err, backend="codex", model=model_name)
                display = built.text
                parsed_cat = built.error_category

        # 防线二（失败后降级重试）：resume 退出码非 0 且结构化错误匹配
        # 明确的 session 不存在语义时，清状态按首轮重试一次。
        if failed and not first:
            # 续轮失败：仅当错误是明确的 resume / session 不存在语义才降级为
            # 首次运行重试。使用 _is_resume_session_lost() 精确判定（不靠裸
            # `missing` / 裸 `not found` 宽正则），因此 missing credentials、
            # missing model、file not found、rate limit、network error、
            # permission denied 等普通错误不会误触发。结构化错误消息只从 JSONL
            # 的 error.message 与 turn.failed.error.message 抽取（兼容 error
            # 为字符串/对象），再与 stderr 合并；**绝不对完整 stdout 文本做
            # 正则**，否则正常的 thread.started 会被误判。
            structured_errs = _extract_codex_error_messages(stdout_text)
            raw_err_check = "\n".join([stderr_text or "", *structured_errs])
            if _is_resume_session_lost(raw_err_check):
                logger.warning("codex resume failed, retrying without resume")
                await terminate_process(process, graceful=False, pgid=pgid)
                clear_initialized(session_dir, backend="codex")
                _delete_codex_thread_id(session_dir)
                retry_cmd = _build_codex_command(safe_prompt, prefs, True, "")
                retry_process = None
                retry_pgid = None
                try:
                    retry_process = await asyncio.create_subprocess_exec(
                        *retry_cmd,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        stdin=asyncio.subprocess.DEVNULL,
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
                        return build_timeout_result(timeout, backend="codex")
                    except (asyncio.CancelledError, Exception):
                        await terminate_process(retry_process, graceful=False, pgid=retry_pgid)
                        raise

                    r_stdout_text = r_stdout.decode("utf-8", errors="replace").strip()
                    r_stderr_text = r_stderr.decode("utf-8", errors="replace").strip()
                    r_display, r_artifacts, r_thread_id, r_parse_failed, r_empty, r_cat = await asyncio.to_thread(
                        _parse_codex_output_ex, r_stdout_text, session_dir, t0, model_name, validated_add_dirs
                    )
                    if r_parse_failed and retry_process.returncode == 0:
                        logger.warning(
                            "codex reported structured error (rc=0): %s",
                            clean_output(r_display or r_stderr_text)[:500],
                        )
                    r_failed = retry_process.returncode != 0 or r_parse_failed
                    if retry_process.returncode != 0:
                        logger.warning(
                            "codex retry exited with code %s: %.200s",
                            retry_process.returncode, r_stderr_text,
                        )
                        r_artifacts = []
                        if not r_parse_failed:
                            raw_err = r_stderr_text or ("" if r_empty else r_display) or "process exited abnormally"
                            built = build_cli_error_result(raw_err, backend="codex", model=model_name)
                            r_display = built.text
                            r_cat = built.error_category
                    if not r_failed and not r_empty:
                        mark_initialized(session_dir, backend="codex")
                        if r_thread_id:
                            _write_codex_thread_id(session_dir, r_thread_id)
                    # Fallback: 重试成功也扫本轮新建/覆盖的文件，与 file_change 合并
                    if not r_failed:
                        extra = await asyncio.to_thread(
                            _collect_fallback_artifacts, session_dir, snapshot_before, t0
                        )
                        if extra:
                            before = len(r_artifacts)
                            r_artifacts = _merge_codex_artifacts(r_artifacts, extra)
                            added = len(r_artifacts) - before
                            if added:
                                logger.info(
                                    "Fallback scan collected %d additional files on retry",
                                    added,
                                )
                    elapsed = time.time() - t0
                    logger.info(
                        "codex retry done: elapsed=%.1fs artifacts=%d output=%d chars failed=%s",
                        elapsed, len(r_artifacts), len(r_display), r_failed,
                    )
                    # Structured upstream status: rate-limit/quota/timeout failures
                    # must reach _run_llm_with_guard so throttle backoff and quota
                    # circuit-breaking actually fire (never collapse to ERROR).
                    if r_failed:
                        retry_status = (
                            status_for_category(r_cat)
                            if r_cat is not ErrorCategory.NONE else RunStatus.ERROR
                        )
                    else:
                        retry_status = RunStatus.OK
                    return RunResult(
                        text=r_display, artifacts=r_artifacts,
                        status=(RunStatus.EMPTY if (r_empty and not r_cat and not r_failed)
                                else retry_status),
                        error_category=r_cat, backend="codex", model=model_name,
                        elapsed_s=elapsed, continued=True,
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

        # S2: only a genuinely non-empty, successful reply marks initialized.
        if first and not failed and not parsed_empty:
            mark_initialized(session_dir, backend="codex")
            if parsed_thread_id:
                _write_codex_thread_id(session_dir, parsed_thread_id)

        # Fallback: 成功就扫本轮新建/覆盖的文件，与 file_change 合并去重。
        # 不能再要求 artifacts 为空——先写出脚本再终端生成 pdf 时会漏文档。
        if not failed:
            extra = await asyncio.to_thread(
                _collect_fallback_artifacts, session_dir, snapshot_before, t0
            )
            if extra:
                before = len(artifacts)
                artifacts = _merge_codex_artifacts(artifacts, extra)
                added = len(artifacts) - before
                if added:
                    logger.info("Fallback scan collected %d additional files", added)

        elapsed = time.time() - t0
        logger.info(
            "codex done: elapsed=%.1fs artifacts=%d output=%d chars failed=%s",
            elapsed, len(artifacts), len(display), failed,
        )
        # S2: unified Empty does not mark .initialized.codex (mark block above
        # is guarded by `not failed` but parse-empty also skips mark).
        if parsed_empty and not failed:
            status = RunStatus.EMPTY
        elif failed:
            # Map the classified category (rate limit / quota / timeout) to the
            # matching RunStatus; only an unclassified failure stays ERROR.
            status = (
                status_for_category(parsed_cat)
                if parsed_cat is not ErrorCategory.NONE else RunStatus.ERROR
            )
        else:
            status = RunStatus.OK
        return RunResult(
            text=display, artifacts=artifacts,
            status=status, error_category=parsed_cat, backend="codex",
            model=model_name, elapsed_s=elapsed, continued=not first,
        )

    except asyncio.TimeoutError:
        logger.warning("codex execution timed out after %ss", timeout)
        await terminate_process(process, graceful=True, pgid=pgid)
        return build_timeout_result(timeout, backend="codex")

    except asyncio.CancelledError:
        # 任务被取消（如重登录前排空）：必须杀掉子进程再传递取消
        await terminate_process(process, graceful=False, pgid=pgid)
        raise

    except FileNotFoundError as e:
        await terminate_process(process, graceful=False, pgid=pgid)
        if _is_cli_binary_missing(e, config.codex_binary_path):
            logger.error("CLI binary not found for %s: %s", "codex", e)
            return RunResult(
                text=format_cli_error("command not found", backend="codex", model=model_name),
                status=RunStatus.ERROR, error_category=ErrorCategory.COMMAND_NOT_FOUND,
                backend="codex", model=model_name,
            )
        logger.exception("Unexpected error running codex: %s", e)
        return RunResult(
            text=format_error(
                "执行出错",
                "这次没处理好，请稍后再试；若一直失败，请到服务器检查登录态与配置。",
            ),
            status=RunStatus.ERROR, error_category=ErrorCategory.ENV_INIT,
            backend="codex", model=model_name,
        )

    except Exception as e:
        logger.exception("Unexpected error running codex: %s", e)
        await terminate_process(process, graceful=False, pgid=pgid)
        return RunResult(
            text=format_error(
                "执行出错",
                "这次没处理好，请稍后再试；若一直失败，请到服务器检查登录态与配置。",
            ),
            status=RunStatus.ERROR, error_category=ErrorCategory.ENV_INIT,
            backend="codex", model=model_name,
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
        _promote_session_auth(codex_dir)


# ---------------------------------------------------------------------------
# Slash command support
# ---------------------------------------------------------------------------

async def _run_codex_subcommand(subcmd_args: list) -> RunResult:
    """Run a short codex subcommand (e.g. ``debug models``) and return cleaned output.

    Timeout is fixed at 30 seconds. Session isolation matches ``run_codex``:
    per-user ``HOME`` / ``CODEX_HOME``, optional ``CODEX_API_KEY`` refill after
    ``sanitize_env``.
    """
    session_dir = ensure_codex_dir()
    codex_dir = os.path.join(session_dir, ".codex")
    cmd = [config.codex_binary_path] + list(subcmd_args)
    process = None
    pgid = None
    try:
        env = sanitize_env(session_dir)
        env["CODEX_HOME"] = os.path.join(session_dir, ".codex")
        env["PAGER"] = "cat"
        env["CI"] = "true"
        env["NONINTERACTIVE"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        raw_key = os.environ.get("CODEX_API_KEY")
        if raw_key:
            env["CODEX_API_KEY"] = raw_key

        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.DEVNULL,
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
            logger.warning(
                "codex %s exited with code %s",
                " ".join(subcmd_args),
                process.returncode,
            )
            return build_cli_error_result(
                stderr_text or stdout_text or "终端指令执行失败",
                backend="codex",
            )

        cleaned = clean_output(stdout_text)
        if not cleaned:
            return RunResult(text=EMPTY_REPLY, status=RunStatus.EMPTY, backend="codex")
        cleaned = redact_sensitive_text(cleaned, session_dir=session_dir)
        return RunResult(text=cleaned, status=RunStatus.OK, backend="codex")

    except asyncio.TimeoutError:
        await terminate_process(process, graceful=True, pgid=pgid)
        return build_timeout_result(30, backend="codex")
    except asyncio.CancelledError:
        await terminate_process(process, graceful=False, pgid=pgid)
        raise
    except FileNotFoundError as e:
        await terminate_process(process, graceful=False, pgid=pgid)
        if _is_cli_binary_missing(e, config.codex_binary_path):
            logger.error("CLI binary not found for %s: %s", "codex", e)
            return RunResult(
                text=format_cli_error("command not found", backend="codex"),
                status=RunStatus.ERROR, error_category=ErrorCategory.COMMAND_NOT_FOUND,
                backend="codex",
            )
        logger.exception("codex subcommand error: %s", e)
        return RunResult(
            text=format_error("执行出错", "命令执行失败，请稍后重试。"),
            status=RunStatus.ERROR, error_category=ErrorCategory.ENV_INIT,
            backend="codex",
        )
    except Exception as e:
        logger.exception("codex subcommand error: %s", e)
        await terminate_process(process, graceful=False, pgid=pgid)
        return RunResult(
            text=format_error("执行出错", "命令执行失败，请稍后重试。"),
            status=RunStatus.ERROR, error_category=ErrorCategory.ENV_INIT,
            backend="codex",
        )

    finally:
        if process is not None:
            await terminate_process(
                process,
                graceful=process.returncode is None,
                pgid=pgid,
            )
        _promote_session_auth(codex_dir)


def _parse_codex_models(output: str) -> list[str]:
    """Loose-parse model slug list from ``codex debug models`` stdout.

    Accepts JSON (any shape with ``slug`` fields, or a ``models`` array of
    strings/objects) and falls back to line-oriented text (one name per line,
    optional leading bullets).
    """
    if not output or not output.strip():
        return []

    text = output.strip()
    models: list[str] = []
    seen: set[str] = set()

    def _add(name: str) -> None:
        name = (name or "").strip()
        if not name or name in seen:
            return
        # Skip obvious non-slug noise
        if name.startswith(("[", "{", "(", "<")):
            return
        if name in (EMPTY_REPLY, "(empty response)"):
            return
        seen.add(name)
        models.append(name)

    def _walk(obj, *, under_models: bool = False) -> None:
        if isinstance(obj, dict):
            slug = obj.get("slug")
            if isinstance(slug, str) and slug.strip():
                _add(slug)
            elif under_models:
                # Inside a models array: accept id/name/model when slug absent
                for key in ("id", "name", "model"):
                    val = obj.get(key)
                    if isinstance(val, str) and val.strip():
                        _add(val)
                        break
            # Prefer the conventional "models" key, then recurse the rest
            if "models" in obj:
                _walk(obj["models"], under_models=True)
            for k, v in obj.items():
                if k == "models":
                    continue
                _walk(v, under_models=False)
        elif isinstance(obj, list):
            for item in obj:
                if isinstance(item, str) and under_models:
                    _add(item)
                else:
                    _walk(item, under_models=under_models)

    # Try full-text JSON first, then per-line JSON (JSONL-ish).
    try:
        data = json.loads(text)
        # Top-level bare list of strings counts as a models array
        if isinstance(data, list) and data and all(isinstance(x, str) for x in data):
            _walk(data, under_models=True)
        else:
            _walk(data)
    except (json.JSONDecodeError, TypeError, ValueError):
        for line in text.splitlines():
            line = line.strip()
            if not line or not line.startswith(("{", "[")):
                continue
            try:
                piece = json.loads(line)
                if isinstance(piece, list) and piece and all(isinstance(x, str) for x in piece):
                    _walk(piece, under_models=True)
                else:
                    _walk(piece)
            except (json.JSONDecodeError, TypeError, ValueError):
                continue

    if models:
        return models

    # Line-oriented fallback (only when JSON yielded nothing useful)
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        # Strip common bullets / list markers
        for prefix in ("* ", "- ", "• ", "· "):
            if line.startswith(prefix):
                line = line[len(prefix):].strip()
                break
        # Take first token; drop trailing parenthetical notes
        token = line.split()[0] if line.split() else ""
        token = token.split("(")[0].strip().rstrip(",;:")
        if token and not token.endswith(":") and not token.lower().startswith("available"):
            _add(token)

    return models


async def _fetch_codex_model_list() -> list[str] | None:
    """Return live model slugs, or None if the list cannot be retrieved.

    Tries ``codex debug models`` first, then ``codex debug models --bundled``.
    Strict: empty / error / bridge-formatted failure → None (caller must not write prefs).
    """
    for args in (["debug", "models"], ["debug", "models", "--bundled"]):
        sub = await _run_codex_subcommand(args)
        if not sub.ok:
            continue
        output = sub.text
        models = _parse_codex_models(output)
        if models:
            return models
    return None


def _builtin_codex_models_note() -> str:
    """Fallback reference list when live ``debug models`` is unavailable."""
    return (
        format_info('codex 可用模型（参考）', '暂时无法从本机 `codex debug models` 拉取实时列表，以下为常见模型名，以你的 OpenAI 账户实际可用为准：\n\n- `gpt-5.1-codex`\n- `gpt-5.1`\n- `gpt-5-codex`\n- `gpt-5`\n- `gpt-4.1`\n\n请稍后重试 `/models`，或直接 `/model <名称>`（会校验实时列表）。')
    )


async def _cmd_model(args: str) -> str:
    """Handle /model <name>: validate against ``codex debug models``, then save.

    Strict: list fetch failure or unknown name → refuse and do not write prefs.
    Matching order (same as agy): exact match, then first prefix match.
    """
    name = args.strip()
    if not name:
        prefs = load_prefs()
        model_label = format_model_label(prefs.get("model", ""))
        return format_info(
            "当前模型",
            f"`{model_label}`\n\n用 `/models` 查看可用模型，`/model <名称>` 切换。",
        )

    models = await _fetch_codex_model_list()
    if models is None:
        return format_error('无法获取模型列表')

    def _apply(model_name: str) -> str:
        _, embedded = parse_model_effort(model_name)
        if embedded:
            update_active_prefs(model=model_name, effort="")
        else:
            update_active_prefs(model=model_name)
        return format_ok('模型已切换', f'codex / `{format_model_label(model_name)}`', inline=True)

    # Exact match
    if name in models:
        return _apply(name)

    # Prefix match (first hit, same as agy)
    prefix_matches = [m for m in models if m.startswith(name)]
    if prefix_matches:
        return _apply(prefix_matches[0])

    return format_error('模型不存在', f'`{format_model_label(name)}`')


async def _cmd_models() -> str:
    """List codex models via live ``debug models``; fall back to built-in note."""
    models = await _fetch_codex_model_list()
    if models is None:
        return _builtin_codex_models_note()

    lines = [
        format_info('codex 可用模型'),
        "",
        "（via `codex debug models`）",
        "",
    ]
    for m in models:
        lines.append(f"- `{format_model_label(m)}`")
    lines.append("")
    lines.append("用 `/model <名称>` 切换（支持前缀匹配）。")
    return "\n".join(lines)


def _cmd_help() -> str:
    """Build /help response for codex backend."""
    lines = [
        format_info('wechatbridge 支持指令 (codex)'),
        "",
        "**模型控制**",
        "- `/model <名称>` — 切换模型（用 `/models` 查看可用列表）",
        "- `/models` — 查看可用模型列表",
        "- `/backend <agy|grok|codex|dsh|pig>` — 切换助手引擎",
        "",
        "**对话控制**",
        "- `/clear` 或 `/new` — 重置对话（开始新会话）",
        "- `/planning` — 开启/关闭**规划模式**（只读沙箱，近似 plan mode，可带 on/off）",
        "",
        "**工具**",
        "- `/add-dir <路径>` — 添加工作目录（真正生效，后续带 `--add-dir`；`clear` 清空，无参查看列表）",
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


async def handle_codex_slash_command(text: str) -> str | None:
    """Handle /-slash commands for codex backend.

    Returns str for A/B/C classes, None for D class (passthrough to run_codex).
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
        clear_initialized(session_dir, backend="codex")
        _delete_codex_thread_id(session_dir)
        prefs = load_prefs()
        if prefs.get("mode"):
            update_active_prefs(mode="")
        return format_ok('对话已重置')

    if cmd == "/planning":
        arg = args.strip().lower()
        prefs = load_prefs()
        if arg in ("off", "0", "false", "no", "normal", "default", "reset", "clear", "agent") or (not arg and prefs.get("mode") == "plan"):
            update_active_prefs(mode="")
            return format_switch_ok('已退出规划模式', 'codex', format_model_label(prefs.get('model', '')))
        update_active_prefs(mode="plan")
        return format_switch_ok('已开启规划模式', 'codex', format_model_label(prefs.get('model', '')))

    if cmd == "/model":
        return await _cmd_model(args)

    if cmd == "/models":
        return await _cmd_models()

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
            format_ok('已添加工作目录', f'```\n{resolved}\n```\n\n后续对话会带上 `--add-dir`，codex 可读取/写入该目录。')
        )

    if cmd == "/agents":
        # codex 没有独立的 agents 概念，返回内置说明文案
        return (
            format_info('codex 的 agents', 'codex 没有独立的 agents 列表；直接在对话里用自然语言描述你想要的子任务即可，codex 会自行规划执行。')
        )

    if cmd == "/persona":
        return handle_codex_persona(args)

    # /mcp
    if cmd == "/mcp":
        if not config.enable_mcp:
            return format_info('该功能已禁用')
        return (
            format_info('扩展工具说明', '可以直接用自然语言让助手调用已配置的扩展工具。\n\n示例：\n> 用 codegraph 的 search 搜一下 router\n> 帮我查一下这个项目里 xxx 怎么实现的')
        )

    # /agent 已上移到 main.py 统一处理（必须经过危险确认门，不能再绕过）

    # --- D class: passthrough to codex (return None so caller runs run_codex) ---
    return None
