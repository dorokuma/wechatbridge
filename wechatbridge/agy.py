"""
agy CLI runner with per-user session isolation, output cleanup, and timeout protection.
"""

import asyncio
import contextlib
import errno
import json
import logging
import os
import re
import secrets
import shutil
import signal
import stat
import sys
import tempfile
import threading
import time
from urllib.parse import unquote

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows/non-POSIX
    fcntl = None

from .config import config
from . import tavern_rp
from .security import _host_home, _write_persona_atomic, redact_sensitive_text
from .runner_common import (
    MAX_ADD_DIRS,
    _sanitize_prompt_at_paths,
    get_session_dir, ensure_session_dir, is_first_message, mark_initialized, clear_initialized,
    clean_output, load_prefs, save_prefs, is_dangerous, is_sensitive_artifact_path, parse_model_effort,
    sanitize_env, terminate_process, update_active_prefs, canonical_agy_model,
    format_error, format_cli_error, format_timeout_error, format_model_label, _classify_cli_error, EMPTY_REPLY,
    build_cli_error_result, build_timeout_result,
    format_ok, format_warn, format_info, format_notice, format_switch_ok,
    ANSI_RE, HTML_TAG_RE, validate_add_dir, path_is_under,
    _snapshot_regular_files, collect_session_fallback_artifacts, merge_artifact_groups,
    _is_cli_binary_missing, _parse_bare_file_uri, _strip_file_links,
    _BARE_FILE_URI_RE,
    ARTIFACT_FALLBACK_EXTENSIONS,
)
from .result import ErrorCategory, RunResult, RunStatus, status_for_category
from dataclasses import replace

logger = logging.getLogger("agy_runner")

# execve 单参数上限（Linux MAX_ARG_STRLEN = 128KB），留安全余量
_MAX_ARG_BYTES = 120 * 1024

# Bare ``file:///`` mentions inside agy stdout (shared with dsh via
# runner_common._BARE_FILE_URI_RE).

# Matches markdown ``[name](file:///abs | /abs | ./rel | ../rel)`` while
# supporting one level of balanced brackets in display name and one level of
# balanced parentheses in path (e.g. "report (1).pdf"), without greedily
# spanning across multiple links on a line.
_FILE_LINK_RE = re.compile(
    r"\[((?:[^\[\]]|\[[^\[\]]*\])+)\]\((file:///(?:[^()\s]|\([^()\s]*\))+|/(?:[^()\s]|\([^()\s]*\))*|\.\.?/(?:[^()\s]|\([^()\s]*\))+)\)"
)


def extract_artifacts(text: str, session_dir: str = "", allowed_roots: list | None = None) -> list[tuple[str, str]]:
    """Extract (name, absolute_path) tuples of file references from agy output.

    Recognizes (deduplicated, order-preserved):
      - markdown links ``[name](file:///abs/path)``
      - markdown links ``[name](/abs/path)`` and ``[name](./rel/path)`` /
        ``[name](../rel/path)`` — relative paths resolve against *session_dir*
      - bare ``file:///abs/path`` mentions

    Paths are only kept when they resolve inside an allowed root
    (``session_dir``, ``config.agy_scratch_dir``, or any user-approved
    ``--add-dir`` root; ``path_is_under`` realpaths both sides) AND
    ``os.path.exists`` on the resolved target. Emitted paths are the
    canonical ``os.path.realpath`` — the exact same form
    ``send_artifacts_back`` validates — and deduplication happens on that
    canonical path, so several symlink aliases of one file are extracted
    only once. URL-decodes (``urllib.parse.unquote``) percent-encoded
    spaces / CJK.
    """
    if not text:
        return []

    roots: list[str] = []
    for r in ([session_dir] if session_dir else []) + list(allowed_roots or []):
        if r and r not in roots:
            roots.append(r)

    seen: set = set()
    result: list[tuple[str, str]] = []

    def _allowed(abs_path: str) -> bool:
        return any(path_is_under(abs_path, r) for r in roots)

    def _add(name: str, path: str) -> None:
        if path.startswith("file://"):
            # 只剥 "file://"（7 字符），保留 file:///abs 的第三个 "/"。
            path = path[len("file://"):]
        if not path.startswith("/"):
            if session_dir and (path.startswith("./") or path.startswith("../")):
                path = os.path.normpath(os.path.join(session_dir, path))
            elif not roots:
                return  # 无允许根上下文时不解析裸相对名
            else:
                return  # https://, mailto:, bare names, etc.
        name = unquote(name.split("#")[0])
        path = unquote(path.split("#")[0])
        # Collapse any leading "//" produced by file:// + /abs joins.
        abs_path = os.path.normpath(path)
        while abs_path.startswith("//"):
            abs_path = abs_path[1:]
        # 允许根校验只在提供 session_dir/allowed_roots 时启用——无上下文
        # 调用（纯解析/测试）保持原有放行行为。
        if roots:
            # Emit the canonical realpath — the exact same form
            # send_artifacts_back validates — so extract/send never
            # diverge, and dedupe keys on the real target (two symlink
            # aliases of one file are extracted only once). The allow-root
            # check was already realpath-based via path_is_under; this
            # makes the canonical form explicit and checks exists() on
            # the resolved path.
            try:
                real_path = os.path.realpath(abs_path)
            except OSError:
                return
            if not _allowed(real_path):
                return
            if not os.path.exists(real_path):
                return
            abs_path = real_path
        # Dedupe on the normalized (realpath-resolved when roots apply)
        # emitted path so two different symlink aliases of one file are
        # only extracted once — the raw mention text may differ.
        if abs_path not in seen:
            seen.add(abs_path)
            result.append((name, abs_path))

    for m in _FILE_LINK_RE.finditer(text):
        _add(m.group(1), m.group(2))
    # bare file:///path with trailing CJK/punctuation separation.
    # Skip matches still inside a markdown link ``](...file:///...)`` — those
    # were already captured with their display name above.
    for m in _BARE_FILE_URI_RE.finditer(text):
        if m.start() > 0 and text[m.start() - 1] == "(":
            continue
        clean_uri, _ = _parse_bare_file_uri(m.group(0))
        path_part = clean_uri[len("file://"):]
        if path_part.startswith("/"):
            _add(os.path.basename(path_part), clean_uri)

    if result:
        logger.debug("Extracted %d artifacts: %s", len(result), [n for n, _ in result[:3]])
    return result


def _is_transient_stream_error(stderr_text: str) -> str | None:
    """Check if stderr indicates a transient stream error eligible for retry.

    Returns "cascade" for cascade/response timeouts, "stream" for agent stream
    interruption, or None if not retriable.
    """
    if not stderr_text:
        return None
    cat = _classify_cli_error(stderr_text, backend="agy")
    if cat == "cascade_timeout":
        return "cascade"
    if cat == "agent_stream_interrupted":
        return "stream"
    return None


# agy 1.5.31 inline-media budget cap: the two real stderr wordings. The cap
# group deliberately requires a filled-in number, so Go template strings such
# as "(cap %d)" never match.
_INLINE_MEDIA_BUDGET_RE = re.compile(
    r"request\s+inline\s+media\s+budget\s+exceeded"
    r"|exceeds\s+remaining\s+inline\s+media\s+budget\s*\(\s*cap\s*\d+",
    re.IGNORECASE,
)


def _is_inline_media_budget_exceeded(stderr_text: str) -> bool:
    """True when CLEANED agy stderr reports the inline-media budget cap.

    Narrow predicate for the auto fresh-session retry: checks ONLY the cleaned
    stderr (never stdout) and covers exactly the two real agy 1.5.31 wordings.
    """
    if not stderr_text:
        return False
    return bool(_INLINE_MEDIA_BUDGET_RE.search(clean_output(stderr_text)))


def _strip_model_effort_args(cmd: list) -> list:
    """Return *cmd* with ``--model`` / ``--effort`` flags (and values) removed.

    Used whenever a retry must run on the agy DEFAULT model: the Claude quota
    fallback, and the fresh-session retry that follows a quota fallback which
    hit the inline-media budget. Everything from ``-p`` on is the user prompt:
    never filtered, even when the prompt itself is literally ``--model`` /
    ``--effort``.
    """
    out: list = []
    skip_next = False
    for idx, arg in enumerate(cmd):
        if skip_next:
            skip_next = False
            continue
        # Everything from ``-p`` on is the user prompt: never filter it, even
        # when the prompt itself is literally "--model" / "--effort".
        if arg == "-p":
            out.extend(cmd[idx:])
            break
        if arg in ("--model", "--effort"):
            skip_next = True
            continue
        out.append(arg)
    return out


def _agy_env_init_error_result(*, model: str = "") -> RunResult:
    """Standard fail-closed RunResult when session ``.gemini`` ancestor checks fail."""
    return RunResult(
        text=format_error(
            "执行出错",
            "助手环境初始化失败，请到服务器检查 `.gemini` 环境后重试。",
        ),
        status=RunStatus.ERROR,
        error_category=ErrorCategory.ENV_INIT,
        backend="agy",
        model=model,
    )


async def _run_agy_default_model_fallback(
    cmd: list,
    *,
    env: dict,
    session_dir: str,
    timeout, snapshot_before, t0,
    first: bool,
    extract_and_filter,
) -> RunResult | None:
    """Re-run ``cmd`` once without ``--model`` / ``--effort`` (agy default).

    Returns a :class:`RunResult` when the fallback produces a reply (including
    a structured error), else ``None``. Used only for Claude quota fallback.
    """
    antigravity_dir = os.path.join(session_dir, ".gemini", "antigravity-cli")
    if not _validate_agy_dir_ancestors(antigravity_dir, session_dir):
        logger.error(
            "agy gemini dir failed verification before default-model fallback; refusing to run"
        )
        return _agy_env_init_error_result()
    fb_cmd = _strip_model_effort_args(cmd)
    fb_env = dict(env)
    fb_env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
    logger.info("Claude quota exhausted; retrying once with default agy model")
    proc = await asyncio.create_subprocess_exec(
        *fb_cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=session_dir,
        env=fb_env,
        preexec_fn=os.setsid if hasattr(os, "setsid") else None,
    )
    try:
        out_b, err_b = await asyncio.wait_for(
            proc.communicate(), timeout=float(timeout)
        )
    except asyncio.TimeoutError:
        await terminate_process(proc, graceful=True)
        return build_timeout_result(timeout, backend="agy")
    except (asyncio.CancelledError, Exception):
        await terminate_process(proc, graceful=False)
        raise
    out = out_b.decode("utf-8", errors="replace").strip()
    err = err_b.decode("utf-8", errors="replace").strip()
    if proc.returncode == 0:
        artifacts = await asyncio.to_thread(extract_and_filter, out)
        extra = await asyncio.to_thread(
            collect_session_fallback_artifacts,
            session_dir, snapshot_before, t0, ARTIFACT_FALLBACK_EXTENSIONS,
        )
        if extra:
            artifacts = merge_artifact_groups(artifacts, extra)
        cleaned = clean_output(out)
        if not cleaned:
            return RunResult(text=EMPTY_REPLY, artifacts=artifacts,
                             status=RunStatus.EMPTY, backend="agy")
        display = _strip_file_links(cleaned)
        if display:
            display = redact_sensitive_text(display, session_dir=session_dir)
        if first:
            mark_initialized(session_dir, backend="agy")
        return RunResult(text=display, artifacts=artifacts,
                         status=RunStatus.OK, backend="agy")
    # Runtime-audit fix: reap the WHOLE process group of the failed fallback
    # before returning the error -- communicate() only reaps the root, and a
    # surviving background child would keep holding the session files.
    await terminate_process(proc, graceful=False, pgid=proc.pid)
    safe_err = redact_sensitive_text(err or out, session_dir=session_dir)
    return build_cli_error_result(
        safe_err or "process exited abnormally", backend="agy"
    )


async def _run_agy_fresh_session_retry(
    fresh_cmd: list,
    *,
    env: dict,
    session_dir: str,
    timeout,
    first_stderr: str,
    model: str,
    extract_and_filter,
    extra_notice: str = "",
    out_notices: list[str] | None = None,
) -> RunResult:
    """Retry ONCE in a brand-new agy session after an inline-media-budget error.

    ``fresh_cmd`` must already be built WITHOUT ``-c`` (by the caller, before
    ``-c`` was appended) so the retry keeps --model/--effort/--mode/--add-dir
    and the original prompt / attachment @paths while starting a fresh session.
    The caller must have reaped the first-round process group and cleared
    ``.initialized.agy`` already.

    Uses its own snapshot/t0 (taken here, right before spawning) and its own
    process group; never loops. On retry rc==0 with non-empty cleaned output:
    marks initialized unconditionally, ``continued=False``, extracts artifacts
    (explicit links + post-retry fallback scan) and prefixes the short
    new-session notice. On retry failure/timeout the same notice is prefixed
    to the error/timeout card. Retry EMPTY stays unmarked and does not retry.
    ``extra_notice`` (e.g. the default-model switch notice of a quota-fallback
    retry) is prefixed BEFORE the new-session notice, but ONLY on success --
    a failed retry keeps the user's preferences untouched.
    """
    antigravity_dir = os.path.join(session_dir, ".gemini", "antigravity-cli")
    if not _validate_agy_dir_ancestors(antigravity_dir, session_dir):
        logger.error(
            "agy gemini dir failed verification before fresh-session retry; refusing to run"
        )
        return _agy_env_init_error_result(model=model)
    notice = format_notice("已开启新会话", "旧对话媒体超限，旧上下文未继承。")
    snapshot_before = await asyncio.to_thread(_snapshot_regular_files, [session_dir])
    t0 = time.time()
    r_env = dict(env)
    r_env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
    r_process = None
    try:
        r_process = await asyncio.create_subprocess_exec(
            *fresh_cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=session_dir,
            env=r_env,
            preexec_fn=os.setsid if hasattr(os, "setsid") else None,
        )
        r_stdout_b, r_stderr_b = await asyncio.wait_for(
            r_process.communicate(), timeout=float(timeout)
        )
    except asyncio.TimeoutError:
        # 重试进程也必须回收，否则超时后成为孤儿进程
        logger.warning(
            "agy fresh-session retry timed out after %ss, terminating retry process",
            timeout,
        )
        await terminate_process(r_process, graceful=True)
        result = build_timeout_result(timeout, backend="agy")
        return replace(result, text=notice + "\n\n" + result.text, model=model)
    except (asyncio.CancelledError, Exception):
        await terminate_process(r_process, graceful=False)
        raise

    r_stdout_text = r_stdout_b.decode("utf-8", errors="replace").strip()
    r_stderr_text = r_stderr_b.decode("utf-8", errors="replace").strip()

    if r_process.returncode != 0:
        # Non-zero retry: even non-empty stdout is NOT a success reply, never
        # mark initialized, never loop. Classify from the retry stderr, else
        # fall back to the first-round stderr that triggered this retry.
        safe_r_stderr = redact_sensitive_text(r_stderr_text, session_dir=session_dir)
        safe_first_stderr = redact_sensitive_text(first_stderr, session_dir=session_dir)
        logger.warning(
            "agy fresh-session retry exited with code %s: %.200s",
            r_process.returncode, safe_r_stderr,
        )
        err = build_cli_error_result(
            safe_r_stderr or safe_first_stderr, backend="agy", model=model
        )
        return replace(err, text=notice + "\n\n" + err.text)

    r_cleaned = clean_output(r_stdout_text)
    if not r_cleaned:
        # EMPTY retry: stay unmarked, never loop.
        return RunResult(
            text=_strip_file_links(EMPTY_REPLY), artifacts=[],
            status=RunStatus.EMPTY, backend="agy", model=model, continued=False,
        )

    # Retry succeeded in the fresh session: unconditional mark_initialized
    # (the old flag was cleared), this reply is NOT a continuation, artifacts
    # = explicit links + post-retry fallback scan, notice prefixed.
    r_artifacts = await asyncio.to_thread(extract_and_filter, r_stdout_text)
    r_extra = await asyncio.to_thread(
        collect_session_fallback_artifacts,
        session_dir, snapshot_before, t0, ARTIFACT_FALLBACK_EXTENSIONS,
    )
    if r_extra:
        r_artifacts = merge_artifact_groups(r_artifacts, r_extra)
    r_display = _strip_file_links(r_cleaned)
    if r_display:
        r_display = redact_sensitive_text(r_display, session_dir=session_dir)
    mark_initialized(session_dir, backend="agy")
    prefixes = [p for p in (extra_notice, notice) if p]
    if out_notices is not None and prefixes:
        out_notices.extend(prefixes)
    return RunResult(
        text="\n\n".join(prefixes) + "\n\n" + r_display, artifacts=r_artifacts,
        status=RunStatus.OK, backend="agy", model=model, continued=False,
    )


_MAX_AGY_TOKEN_BYTES = 1024 * 1024


def _host_agy_token_path() -> str:
    """Return the bridge host user's real antigravity-oauth-token path."""
    host_home = _host_home()
    if host_home == "~":
        return os.path.expanduser(
            "~/.gemini/antigravity-cli/antigravity-oauth-token"
        )
    return os.path.join(
        host_home, ".gemini", "antigravity-cli", "antigravity-oauth-token"
    )


def _session_auth_is_regular(path: str) -> bool:
    """True if *path* exists as a regular file (lstat, no symlink follow)."""
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _is_same_dir(path_a: str, path_b: str) -> bool:
    """True if *path_a* and *path_b* refer to the same directory (realpath or samefile)."""
    try:
        if os.path.realpath(path_a) == os.path.realpath(path_b):
            return True
    except OSError:
        pass
    try:
        if os.path.exists(path_a) and os.path.exists(path_b) and os.path.samefile(path_a, path_b):
            return True
    except OSError:
        pass
    return False


def _is_same_file_lstat(dest: str, host_target: str) -> bool:
    """True if existing *dest* (via lstat) shares inode/device with *host_target* (via stat)."""
    try:
        if os.path.exists(dest) and os.path.exists(host_target):
            return os.path.samestat(os.lstat(dest), os.stat(host_target))
    except OSError:
        pass
    return False


def _resolve_agy_dir_ancestors(antigravity_dir: str, session_dir: str = "") -> tuple[str, str, str]:
    """Return ``(session_dir, gemini_dir, norm_antigravity_dir)`` without resolving symlinks."""
    norm_agy = os.path.normpath(antigravity_dir)
    if session_dir:
        sess = os.path.normpath(session_dir)
        return sess, os.path.join(sess, ".gemini"), norm_agy
    parent = os.path.dirname(norm_agy)
    if os.path.basename(norm_agy) == "antigravity-cli" and os.path.basename(parent) == ".gemini":
        return os.path.dirname(parent), parent, norm_agy
    return "", "", norm_agy


def _is_same_home_as_host(session_dir: str) -> bool:
    """True when *session_dir* itself is the bridge host HOME (self-protection exemption)."""
    if not session_dir:
        return False
    host_home = _host_home()
    if host_home == "~":
        host_home = os.path.expanduser("~")
    return _is_same_dir(session_dir, host_home)


def _validate_agy_dir_ancestors(antigravity_dir: str, session_dir: str = "") -> bool:
    """Reject symlinked or escaping ``.gemini`` / ``antigravity-cli`` ancestors.

    Checks each level with ``os.lstat`` (never following symlinks) and ensures
    resolved ``realpath`` stays under ``realpath(session_dir)``. Same-HOME /
    same-host-dir self-protection is exempted so a host whose own ``~/.gemini``
    is symlinked is never blocked when running in host-home mode.
    """
    sess, gemini_dir, norm_agy = _resolve_agy_dir_ancestors(antigravity_dir, session_dir)
    host_dir = os.path.normpath(os.path.dirname(_host_agy_token_path()))
    if norm_agy == host_dir or _is_same_home_as_host(sess):
        return True

    sess_real = ""
    if sess:
        try:
            sess_real = os.path.realpath(sess)
        except OSError:
            logger.warning(
                "Refusing agy auth dir with unresolvable session dir %s",
                redact_sensitive_text(sess),
            )
            return False

    for p in [d for d in (gemini_dir, norm_agy) if d]:
        try:
            st = os.lstat(p)
        except FileNotFoundError:
            continue
        except OSError as e:
            logger.warning(
                "Refusing agy auth dir %s (lstat failed: %s)",
                redact_sensitive_text(p, session_dir=sess),
                redact_sensitive_text(str(e), session_dir=sess),
            )
            return False
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            logger.warning(
                "Refusing symlinked/non-dir agy auth ancestor %s",
                redact_sensitive_text(p, session_dir=sess),
            )
            return False
        if sess_real and not path_is_under(p, sess_real):
            logger.warning(
                "Refusing escaped agy auth ancestor %s",
                redact_sensitive_text(p, session_dir=sess),
            )
            return False
    return True


def _is_valid_agy_oauth_token_bytes(raw_bytes: bytes) -> bool:
    """In-memory strict JSON schema validator for antigravity-oauth-token bytes."""
    if not raw_bytes or len(raw_bytes) > _MAX_AGY_TOKEN_BYTES:
        return False
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    tok = data.get("token")
    if not isinstance(tok, dict):
        return False
    access = tok.get("access_token")
    refresh = tok.get("refresh_token")
    has_access = isinstance(access, str) and bool(access.strip())
    has_refresh = isinstance(refresh, str) and bool(refresh.strip())
    return has_access or has_refresh


def _read_regular_agy_token(
    path: str, *, validate: bool = False,
) -> tuple[bytes, os.stat_result] | None:
    """Read a regular antigravity-oauth-token in a single O_NOFOLLOW fd open.

    Returns ``(raw_bytes, fstat_result)`` or ``None`` if *path* is not a
    non-empty regular file within ``_MAX_AGY_TOKEN_BYTES``, unreadable, or
    (when *validate* is True) fails strict OAuth JSON schema validation.
    Never logs token values.
    """
    fd = -1
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > _MAX_AGY_TOKEN_BYTES:
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_size <= 0 or fst.st_size > _MAX_AGY_TOKEN_BYTES:
            return None
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_AGY_TOKEN_BYTES:
                return None
            chunks.append(chunk)
        if total <= 0:
            return None
        raw = b"".join(chunks)
    except OSError:
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if validate and not _is_valid_agy_oauth_token_bytes(raw):
        return None
    return raw, fst


def _validate_agy_oauth_token_file(path: str) -> bool:
    """Strictly validate a candidate antigravity-oauth-token file before promote.

    Requires a non-empty regular file (``O_NOFOLLOW``, refuses symlinks), valid
    UTF-8 JSON ``dict``, with top-level ``"token"`` being a ``dict`` containing
    a non-empty string ``"access_token"`` or ``"refresh_token"``. Never logs
    token values.
    """
    return _read_regular_agy_token(path, validate=True) is not None


def _atomic_write_agy_auth_bytes(
    payload: bytes, dst: str, *, source_stat: os.stat_result | None = None,
) -> bool:
    """Atomically write *payload* to *dst* with 0600 permissions.

    Uses a random sibling temp file opened with ``O_CREAT|O_EXCL|O_NOFOLLOW``
    and mode ``0o600``, optionally preserves ``(st_atime_ns, st_mtime_ns)``
    from *source_stat*, and commits via ``os.replace``. Never logs token values.
    """
    if not payload or len(payload) > _MAX_AGY_TOKEN_BYTES:
        return False
    dst_dir = os.path.dirname(dst)
    tmp_path = os.path.join(
        dst_dir,
        f".antigravity-oauth-token.tmp.{os.getpid()}.{secrets.token_hex(8)}",
    )
    wflags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    tmp_created = False
    try:
        wfd = os.open(tmp_path, wflags, 0o600)
        tmp_created = True
        with os.fdopen(wfd, "wb") as fout:
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            fout.write(payload)
            fout.flush()
        if source_stat is not None:
            try:
                os.utime(tmp_path, ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns))
            except OSError:
                pass
        os.replace(tmp_path, dst)
        tmp_created = False
        return True
    except OSError as e:
        logger.error(
            "Atomic copy agy token -> %s failed: %s",
            redact_sensitive_text(dst),
            redact_sensitive_text(str(e)),
        )
        return False
    finally:
        if tmp_created:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _atomic_copy_agy_auth(src: str, dst: str) -> bool:
    """Atomically copy regular file *src* -> *dst* with 0600 permissions."""
    read_res = _read_regular_agy_token(src, validate=False)
    if read_res is None:
        logger.error(
            "Atomic read agy token %s failed",
            redact_sensitive_text(src),
        )
        return False
    payload, src_stat = read_res
    return _atomic_write_agy_auth_bytes(payload, dst, source_stat=src_stat)


def _atomic_replace_agy_symlink(target: str, dest: str) -> bool:
    """Atomically replace *dest* with a symlink pointing to *target*.

    Creates a random sibling symlink in ``dirname(dest)`` and commits via
    ``os.replace`` so concurrent readers never observe an ``ENOENT`` window.
    Falls back to atomic 0600 file copy when symlinks are unsupported.
    """
    dest_dir = os.path.dirname(dest)
    tmp_link = os.path.join(
        dest_dir,
        f".antigravity-oauth-token.lnk.{os.getpid()}.{secrets.token_hex(8)}",
    )
    tmp_created = False
    try:
        os.symlink(target, tmp_link)
        tmp_created = True
        os.replace(tmp_link, dest)
        tmp_created = False
        return True
    except OSError as sym_err:
        logger.warning(
            "Atomic symlink %s -> %s failed (%s); falling back to atomic copy",
            redact_sensitive_text(dest),
            redact_sensitive_text(target),
            redact_sensitive_text(str(sym_err)),
        )
        if tmp_created:
            try:
                os.unlink(tmp_link)
            except OSError:
                pass
            tmp_created = False
        return _atomic_copy_agy_auth(target, dest)
    finally:
        if tmp_created:
            try:
                os.unlink(tmp_link)
            except OSError:
                pass


_AGY_HOST_LOCK_TIMEOUT_S = 5.0
_AGY_HOST_LOCK_POLL_S = 0.02


class _AgyAuthCancelledError(Exception):
    """Internal sentinel raised when an offloaded agy auth lock wait is cancelled."""


def _agy_dest_matches_stat(dest: str, expected_stat: os.stat_result) -> bool:
    """Return True iff *dest* is still the exact same regular file snapshot."""
    try:
        cur_st = os.lstat(dest)
    except OSError:
        return False
    return stat.S_ISREG(cur_st.st_mode) and (
        cur_st.st_dev,
        cur_st.st_ino,
        cur_st.st_mtime_ns,
        cur_st.st_size,
    ) == (
        expected_stat.st_dev,
        expected_stat.st_ino,
        expected_stat.st_mtime_ns,
        expected_stat.st_size,
    )


@contextlib.contextmanager
def _agy_host_auth_lock(
    target_dir: str,
    *,
    timeout_s: float | None = None,
    poll_interval_s: float | None = None,
    cancel_event: threading.Event | None = None,
):
    """Acquire a bounded cross-process exclusive flock in *target_dir* for host token writes.

    Opens ``.antigravity-oauth-token.lock`` with ``O_CREAT|O_RDWR|O_NOFOLLOW``
    (0600) and polls ``fcntl.flock(LOCK_EX | LOCK_NB)`` at *poll_interval_s*
    (default 0.02s) until *timeout_s* (default 5.0s) elapses, raising
    ``TimeoutError`` on expiry or ``_AgyAuthCancelledError`` if *cancel_event*
    is set before, during, or right after acquisition. Never unlinks the lock
    file on release so concurrent processes never diverge onto distinct inodes.
    Degrades safely to a no-op when ``fcntl`` is unavailable (e.g. Windows).
    """
    if cancel_event is not None and cancel_event.is_set():
        raise _AgyAuthCancelledError("agy host auth lock cancelled")
    if fcntl is None:
        yield
        return
    lock_path = os.path.join(target_dir, ".antigravity-oauth-token.lock")
    lock_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, lock_flags, 0o600)
    locked = False
    effective_timeout = (
        _AGY_HOST_LOCK_TIMEOUT_S if timeout_s is None else float(timeout_s)
    )
    effective_poll = max(
        0.001,
        _AGY_HOST_LOCK_POLL_S if poll_interval_s is None else float(poll_interval_s),
    )
    try:
        if hasattr(os, "fchmod"):
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        deadline = time.monotonic() + max(0.0, effective_timeout)
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise _AgyAuthCancelledError("agy host auth lock cancelled")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except BlockingIOError:
                pass
            except OSError as e:
                if e.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                    raise
            if cancel_event is not None and cancel_event.is_set():
                raise _AgyAuthCancelledError("agy host auth lock cancelled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"Timed out acquiring agy host auth lock after {effective_timeout:.1f}s"
                )
            step = min(effective_poll, remaining)
            if cancel_event is not None:
                if cancel_event.wait(step):
                    raise _AgyAuthCancelledError("agy host auth lock cancelled")
            else:
                time.sleep(step)
        if cancel_event is not None and cancel_event.is_set():
            raise _AgyAuthCancelledError("agy host auth lock cancelled")
        yield
    finally:
        if locked:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


def _promote_session_agy_auth(
    antigravity_dir: str,
    *,
    cancel_event: threading.Event | None = None,
) -> bool:
    """Promote a refreshed regular session antigravity-oauth-token back to host.

    agy refreshes expiring OAuth tokens via temp-file + rename, replacing the
    session symlink with a regular file. Validates via a single O_NOFOLLOW fd
    read, guards against symlinked ancestors / same-inode self-clobber / newer
    host credentials (``mtime_ns`` checked under cross-process ``flock``),
    writes back the exact validated bytes atomically (0600, preserving source
    timestamps, creating 0700 host dir if missing) to ``realpath(host)``, and
    atomically replaces ``dest`` with a symlink after verifying ``dest`` still
    matches the snapshotted regular file identity. Also repairs a tampered or
    divergent session leaf symlink back to host. Honors cooperative
    *cancel_event* without emitting error logs or writing/re-linking stale state.
    Never unlinks an invalid regular session file on validation or write failure.
    """
    if cancel_event is not None and cancel_event.is_set():
        return False
    if not _validate_agy_dir_ancestors(antigravity_dir):
        return False
    dest = os.path.join(antigravity_dir, "antigravity-oauth-token")
    host = _host_agy_token_path()
    host_dir = os.path.dirname(host)
    if _is_same_dir(antigravity_dir, host_dir):
        return True

    host_exists = os.path.isfile(host)
    host_target = os.path.realpath(host) if host_exists else host
    if host_exists and _is_same_file_lstat(dest, host_target):
        return True

    # Repair tampered/divergent leaf symlink (e.g. pointed to ~/.ssh or /etc/shadow)
    if os.path.islink(dest):
        if host_exists:
            try:
                dest_real = os.path.realpath(dest)
            except OSError:
                dest_real = ""
            if dest_real != host_target:
                if cancel_event is not None and cancel_event.is_set():
                    return False
                logger.warning(
                    "Repairing divergent session agy token symlink %s -> %s",
                    redact_sensitive_text(dest),
                    redact_sensitive_text(host_target),
                )
                return _atomic_replace_agy_symlink(host_target, dest)
        return True

    if not _session_auth_is_regular(dest):
        return True

    dest_read = _read_regular_agy_token(dest, validate=True)
    if dest_read is None:
        logger.warning(
            "Refusing to promote invalid/corrupt session agy token %s (host %s untouched)",
            redact_sensitive_text(dest),
            redact_sensitive_text(host),
        )
        return False
    raw_bytes, dest_stat = dest_read

    # Read-only fast-path before acquiring the write lock: when host_target
    # already exists, passes strict OAuth JSON validation, and is strictly newer
    # than dest, atomically re-link dest -> host_target without writing to
    # target_dir (supports :ro / 0o500 external vaults). In-lock re-check below
    # remains intact to guard against concurrent writes.
    if host_exists:
        pre_host_read = _read_regular_agy_token(host_target, validate=True)
        if pre_host_read is not None:
            _, pre_host_stat = pre_host_read
            if pre_host_stat.st_mtime_ns > dest_stat.st_mtime_ns:
                if cancel_event is not None and cancel_event.is_set():
                    return False
                if not _agy_dest_matches_stat(dest, dest_stat):
                    logger.info(
                        "Session agy token %s changed during promote; skipping re-link",
                        redact_sensitive_text(dest),
                    )
                    return False
                logger.info(
                    "Host agy token %s is newer than session token; re-linking without overwrite",
                    redact_sensitive_text(host_target),
                )
                return _atomic_replace_agy_symlink(host_target, dest)

    if cancel_event is not None and cancel_event.is_set():
        return False

    target_dir = os.path.dirname(host_target)
    try:
        if not os.path.isdir(target_dir):
            os.makedirs(target_dir, mode=0o700, exist_ok=True)
            try:
                os.chmod(target_dir, 0o700)
            except OSError:
                pass
    except OSError as e:
        logger.error(
            "Cannot create host agy dir %s: %s",
            redact_sensitive_text(target_dir),
            redact_sensitive_text(str(e)),
        )
        return False

    if cancel_event is not None and cancel_event.is_set():
        return False

    # Concurrent mtime_ns rollback guard + atomic host write serialized under
    # cross-process LOCK_EX so sibling instances or `agy login` cannot interleave
    # between mtime_ns check and os.replace.
    host_newer = False
    try:
        with _agy_host_auth_lock(target_dir, cancel_event=cancel_event):
            if cancel_event is not None and cancel_event.is_set():
                return False
            host_read = _read_regular_agy_token(host_target, validate=True)
            if host_read is not None:
                _, host_stat = host_read
                if host_stat.st_mtime_ns > dest_stat.st_mtime_ns:
                    host_newer = True
            if not host_newer:
                if cancel_event is not None and cancel_event.is_set():
                    return False
                if not _atomic_write_agy_auth_bytes(
                    raw_bytes, host_target, source_stat=dest_stat
                ):
                    logger.error(
                        "Promote session agy token failed; keeping %s (host %s untouched)",
                        redact_sensitive_text(dest),
                        redact_sensitive_text(host_target),
                    )
                    return False
    except _AgyAuthCancelledError:
        return False
    except (OSError, TimeoutError) as e:
        logger.error(
            "Failed to acquire agy host auth lock in %s: %s",
            redact_sensitive_text(target_dir),
            redact_sensitive_text(str(e)),
        )
        return False

    if cancel_event is not None and cancel_event.is_set():
        return False

    if host_newer:
        if not _agy_dest_matches_stat(dest, dest_stat):
            logger.info(
                "Session agy token %s changed during promote; skipping re-link",
                redact_sensitive_text(dest),
            )
            return False
        logger.info(
            "Host agy token %s is newer than session token; re-linking without overwrite",
            redact_sensitive_text(host_target),
        )
        return _atomic_replace_agy_symlink(host_target, dest)

    try:
        host_real = os.path.realpath(host_target)
    except OSError:
        host_real = host_target
    if cancel_event is not None and cancel_event.is_set():
        return False
    if not _agy_dest_matches_stat(dest, dest_stat):
        logger.info(
            "Session agy token %s changed during promote; skipping re-link",
            redact_sensitive_text(dest),
        )
        return False
    if not _atomic_replace_agy_symlink(host_real, dest):
        return False
    logger.info(
        "Promoted session antigravity-oauth-token -> %s",
        redact_sensitive_text(host_real),
    )
    return True


_ORIG_PROMOTE_SESSION_AGY_AUTH = _promote_session_agy_auth


async def _promote_session_agy_auth_async(antigravity_dir: str) -> None:
    """Offload session OAuth token promotion (and bounded host flock wait) off the event loop."""
    cancel_event = threading.Event()
    try:
        if _promote_session_agy_auth is _ORIG_PROMOTE_SESSION_AGY_AUTH:
            await asyncio.to_thread(
                _promote_session_agy_auth,
                antigravity_dir,
                cancel_event=cancel_event,
            )
        else:
            await asyncio.to_thread(_promote_session_agy_auth, antigravity_dir)
    except asyncio.CancelledError:
        cancel_event.set()
        logger.warning(
            "Cancelled while promoting session agy auth in %s",
            redact_sensitive_text(antigravity_dir),
        )
        raise
    except BaseException:
        cancel_event.set()
        raise


def _sync_agy_auth(
    antigravity_dir: str,
    *,
    cancel_event: threading.Event | None = None,
) -> bool:
    """Make session antigravity-oauth-token track host OAuth credentials via symlink.

    Legacy smooth-upgrade guard when session ``token_dst`` is a regular file:
      - Host ``token_src`` missing: validate and promote ``token_dst`` to host.
      - Host ``token_src`` present: when ``src_stat.st_mtime_ns >= dst_stat.st_mtime_ns``,
        verify ``host_target`` first — if host is empty/corrupt while ``token_dst``
        is valid OAuth JSON, promote ``token_dst`` to repair host before symlinking;
        if host is 0-byte and ``token_dst`` is non-empty, refuse to clobber
        ``token_dst``; otherwise atomically replace ``token_dst`` with a symlink to
        ``realpath(token_src)``. When ``dst_stat.st_mtime_ns > src_stat.st_mtime_ns``,
        promote only if ``token_dst`` passes strict validation (never unlinking an
        invalid regular ``token_dst``).
    Falls back to atomic file copy (0600) if symlinks are unsupported.
    """
    if cancel_event is not None and cancel_event.is_set():
        return False
    if not _validate_agy_dir_ancestors(antigravity_dir):
        return False

    def _promote() -> bool:
        if _promote_session_agy_auth is _ORIG_PROMOTE_SESSION_AGY_AUTH:
            return _promote_session_agy_auth(antigravity_dir, cancel_event=cancel_event)
        return _promote_session_agy_auth(antigravity_dir)

    token_src = _host_agy_token_path()
    host_dir = os.path.dirname(token_src)
    token_dst = os.path.join(antigravity_dir, "antigravity-oauth-token")
    if _is_same_dir(antigravity_dir, host_dir):
        return os.path.isfile(token_src)

    host_exists = os.path.isfile(token_src)
    host_target = os.path.realpath(token_src) if host_exists else token_src
    if host_exists and _is_same_file_lstat(token_dst, host_target):
        return True

    if _session_auth_is_regular(token_dst):
        if not host_exists:
            return _promote()
        try:
            dst_stat = os.lstat(token_dst)
            src_stat = os.stat(host_target)
        except OSError as e:
            logger.warning(
                "Failed to stat agy auth files: %s",
                redact_sensitive_text(str(e)),
            )
            return False
        if os.path.samestat(dst_stat, src_stat):
            return True
        if src_stat.st_mtime_ns >= dst_stat.st_mtime_ns:
            host_valid = _read_regular_agy_token(host_target, validate=True) is not None
            if not host_valid:
                if _read_regular_agy_token(token_dst, validate=True) is not None:
                    logger.warning(
                        "Host agy token %s is empty/invalid; promoting valid session token instead of overwriting",
                        redact_sensitive_text(host_target),
                    )
                    return _promote()
                if src_stat.st_size <= 0 and dst_stat.st_size > 0:
                    logger.warning(
                        "Refusing to replace non-empty session agy token %s with empty host token %s",
                        redact_sensitive_text(token_dst),
                        redact_sensitive_text(host_target),
                    )
                    return False
            if cancel_event is not None and cancel_event.is_set():
                return False
            if not _agy_dest_matches_stat(token_dst, dst_stat):
                return False
            ok = _atomic_replace_agy_symlink(host_target, token_dst)
            if ok:
                logger.info(
                    "Linked session antigravity-oauth-token -> %s",
                    redact_sensitive_text(host_target),
                )
            return ok
        return _promote()

    if not host_exists:
        return False

    try:
        if (
            os.path.islink(token_dst)
            and os.path.realpath(token_dst) == host_target
            and os.path.isfile(token_dst)
        ):
            return True
    except OSError:
        pass

    if cancel_event is not None and cancel_event.is_set():
        return False
    ok = _atomic_replace_agy_symlink(host_target, token_dst)
    if ok:
        logger.info(
            "Linked session antigravity-oauth-token -> %s",
            redact_sensitive_text(host_target),
        )
    return ok


_ORIG_SYNC_AGY_AUTH = _sync_agy_auth


def _ensure_gemini_dir_core(
    *,
    cancel_event: threading.Event | None = None,
) -> str:
    """Ensure per-user .gemini directory with auth token and default persona.

    Creates session/.gemini/antigravity-cli/ for agy auth and conversations.
    Rejects symlinked ``.gemini`` / ``antigravity-cli`` ancestors before
    ``makedirs`` / ``chmod 0o700`` / auth sync, symlinks host auth token (with
    bidirectional refresh promote), and copies default GEMINI.md (persona) on
    first use. Returns session_dir path (for use as HOME when running agy).
    """
    if cancel_event is not None and cancel_event.is_set():
        return get_session_dir()
    session_dir = ensure_session_dir()
    if cancel_event is not None and cancel_event.is_set():
        return session_dir
    gemini_dir = os.path.join(session_dir, ".gemini")
    antigravity_dir = os.path.join(gemini_dir, "antigravity-cli")
    if not _validate_agy_dir_ancestors(antigravity_dir, session_dir):
        return session_dir
    os.makedirs(antigravity_dir, exist_ok=True)
    # Re-verify after makedirs (mirrors pig.py:263) so a symlink planted before
    # makedirs cannot receive chmod 0o700 or auth symlink writes.
    if not _validate_agy_dir_ancestors(antigravity_dir, session_dir):
        return session_dir
    for d in (gemini_dir, antigravity_dir):
        try:
            if not os.path.islink(d):
                os.chmod(d, 0o700)
        except OSError:
            pass

    if cancel_event is not None and cancel_event.is_set():
        return session_dir
    if _sync_agy_auth is _ORIG_SYNC_AGY_AUTH:
        _sync_agy_auth(antigravity_dir, cancel_event=cancel_event)
    else:
        _sync_agy_auth(antigravity_dir)
    if cancel_event is not None and cancel_event.is_set():
        return session_dir

    # Copy global GEMINI.md persona as default if not yet present
    # agy standard persona file path, managed by agy CLI
    agents_src = os.path.expanduser("~/.gemini/GEMINI.md")
    agents_dst = os.path.join(gemini_dir, "GEMINI.md")
    if not os.path.exists(agents_dst) and os.path.exists(agents_src):
        try:
            with open(agents_src, "rb") as f:
                _write_persona_atomic(agents_dst, f.read())
        except OSError as e:
            logger.warning("Failed to copy default GEMINI.md: %s", e)

    return session_dir


_ORIG_ENSURE_GEMINI_DIR_CORE = _ensure_gemini_dir_core


def ensure_gemini_dir() -> str:
    """Ensure per-user .gemini directory and sync Tavern runtime (sync wrapper)."""
    session_dir = _ensure_gemini_dir_core()
    antigravity_dir = os.path.join(session_dir, ".gemini", "antigravity-cli")
    if not _validate_agy_dir_ancestors(antigravity_dir, session_dir):
        return session_dir
    try:
        tavern_rp.ensure_tavern_runtime(session_dir, rp_enabled=tavern_rp.is_rp_mode_active())
    except (OSError, ValueError, tavern_rp.BridgeLockError) as e:
        logger.warning("Tavern runtime sync skipped: %s", e)
    return session_dir


_ORIG_ENSURE_GEMINI_DIR = ensure_gemini_dir


async def _ensure_gemini_dir_async() -> str:
    """Async variant that offloads auth sync and Tavern runtime locking off the event loop."""
    if ensure_gemini_dir is not _ORIG_ENSURE_GEMINI_DIR:
        return ensure_gemini_dir()
    cancel_event = threading.Event()
    try:
        if _ensure_gemini_dir_core is _ORIG_ENSURE_GEMINI_DIR_CORE:
            session_dir = await asyncio.to_thread(
                _ensure_gemini_dir_core,
                cancel_event=cancel_event,
            )
        else:
            session_dir = await asyncio.to_thread(_ensure_gemini_dir_core)
    except BaseException:
        cancel_event.set()
        raise
    antigravity_dir = os.path.join(session_dir, ".gemini", "antigravity-cli")
    if not _validate_agy_dir_ancestors(antigravity_dir, session_dir):
        return session_dir
    try:
        await tavern_rp.ensure_tavern_runtime_async(
            session_dir, rp_enabled=tavern_rp.is_rp_mode_active()
        )
    except (OSError, ValueError, tavern_rp.BridgeLockError) as e:
        logger.warning("Tavern runtime sync skipped: %s", e)
    return session_dir


# ---------------------------------------------------------------------------
# agy CLI execution
# ---------------------------------------------------------------------------

def _rp_prepare_failure_result(prepared: dict) -> RunResult:
    if prepared.get("code") == "NO_ACTIVE_CARD":
        return RunResult(text=tavern_rp.no_active_card_text(), status=RunStatus.OK, backend="agy")
    return RunResult(
        text=format_error("酒馆 RP", "酒馆准备未完成，请检查插件配置后重试。"),
        status=RunStatus.ERROR, backend="agy",
    )


async def run_agy(prompt: str, timeout: int = None) -> RunResult:
    """RP wrapper; the default runner and all its error paths remain unchanged."""
    if not tavern_rp.is_rp_mode_active():
        return await _run_agy_impl(prompt, timeout)
    try:
        session_dir = await _ensure_gemini_dir_async()
        antigravity_dir = os.path.join(session_dir, ".gemini", "antigravity-cli")
        if not _validate_agy_dir_ancestors(antigravity_dir, session_dir):
            logger.error("agy gemini dir failed verification in RP mode; refusing to run")
            return _agy_env_init_error_result()
        first = is_first_message(session_dir, backend="agy")
        pre = await tavern_rp.prepare_rp_turn(session_dir, first_agy_turn=first)
        if not pre.get("ok"):
            return _rp_prepare_failure_result(pre)
        rp_pre_state = dict(pre)
        rp_notices: list[str] = []
        result = await _run_agy_impl(
            prompt,
            timeout,
            rp_data_dir=tavern_rp.tavern_data_dir(),
            session_dir=session_dir,
            rp_pre_state=rp_pre_state,
            rp_notices=rp_notices,
        )
        if not result.ok:
            return replace(result, artifacts=[])
        if not _validate_agy_dir_ancestors(antigravity_dir, session_dir):
            logger.error("agy gemini dir failed verification before RP finalize; refusing to run")
            return _agy_env_init_error_result()
        post = await tavern_rp.finalize_rp_turn(
            session_dir,
            rp_pre_state["storyKey"],
            rp_pre_state["beforeCount"],
            rp_pre_state.get("beforeLastTurnId", ""),
        )
        if post.get("ok") and post.get("hasNewTurn") and (post.get("formattedText") or post.get("formattedMessages")):
            if first:
                mark_initialized(session_dir, backend="agy")
            raw_msgs = post.get("formattedMessages")
            cleaned_msgs = (
                [
                    redact_sensitive_text(_strip_file_links(m), session_dir=session_dir)
                    for m in raw_msgs
                    if isinstance(m, str) and m.strip()
                ]
                if isinstance(raw_msgs, list)
                else []
            )
            cleaned_msgs = [m for m in cleaned_msgs if m]
            if cleaned_msgs:
                body = cleaned_msgs[0]
                extra_texts = tuple(cleaned_msgs[1:])
            else:
                body = redact_sensitive_text(
                    _strip_file_links(post.get("formattedText") or ""),
                    session_dir=session_dir,
                )
                extra_texts = ()
            if rp_notices:
                notice_block = "\n\n".join(rp_notices)
                raw_limit = getattr(config, "message_chunk_chars", 2000)
                limit = raw_limit if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) else 2000
                if body and len(notice_block) + 2 + len(body) > limit:
                    extra_texts = (body, *extra_texts)
                    body = notice_block
                else:
                    body = notice_block + "\n\n" + body if body else notice_block
            return replace(result, text=body, artifacts=[], extra_texts=extra_texts)
        logger.warning(
            "Tavern RP turn completed without new story floor (ok=%s, hasNewTurn=%s)",
            post.get("ok"),
            post.get("hasNewTurn"),
        )
        fallback = format_info(
            "酒馆 RP",
            "本轮未能生成有效剧情楼层，请重试或发送 `/last` 查看当前楼层。",
        )
        if rp_notices:
            fallback = "\n\n".join(rp_notices) + "\n\n" + fallback
        return replace(result, text=fallback, artifacts=[])
    except (OSError, ValueError, KeyError, tavern_rp.BridgeLockError) as e:
        logger.warning("Tavern RP turn failed (%s)", type(e).__name__)
        return RunResult(
            text=format_error("酒馆 RP", "酒馆准备未完成，请检查插件配置后重试。"),
            status=RunStatus.ERROR,
            backend="agy",
        )


async def _run_agy_impl(
    prompt: str,
    timeout: int = None,
    *,
    rp_data_dir: str = "",
    session_dir: str = "",
    rp_pre_state: dict | None = None,
    rp_notices: list[str] | None = None,
) -> RunResult:
    """Execute agy CLI for a given user message.

    - Creates per-user session directory under config.session_base_dir
    - Applies per-user preferences (model, effort, mode, add_dirs) as CLI flags
    - Runs ``agy [flags] -p <prompt>`` for first message,
      ``agy [flags] -c -p <prompt>`` for subsequent messages
    - Extracts artifacts (file:/// links) from stdout and scratch diff
    - Cleans ANSI / HTML tags from display output
    - Kills process group on timeout and returns a friendly message
    - Never adds system prompts or personality instructions

    Returns:
        tuple[str, list]: (cleaned_display_text, list_of_(name, abs_path)_artifacts)
    """
    if timeout is None:
        timeout = config.agy_timeout

    # argv 单参数上限约 128KB（MAX_ARG_STRLEN），超长 prompt 直接拒绝，避免 E2BIG
    if len(prompt.encode("utf-8", errors="replace")) > _MAX_ARG_BYTES:
        logger.warning("Prompt too large for argv")
        return RunResult(
            text=format_error(
                "消息过长",
                f"这条消息太长了（超过 {_MAX_ARG_BYTES // 1024}KB），请精简或分段发送。",
            ),
            status=RunStatus.ERROR, error_category=ErrorCategory.INPUT_INVALID,
            backend="agy",
        )

    t0 = time.time()
    session_dir = session_dir or await _ensure_gemini_dir_async()
    antigravity_dir = os.path.join(session_dir, ".gemini", "antigravity-cli")
    if not _validate_agy_dir_ancestors(antigravity_dir, session_dir):
        logger.error("agy gemini dir failed verification; refusing to run")
        return _agy_env_init_error_result()

    # Audit logging
    if rp_data_dir:
        logger.info("[AUDIT] rp_prompt_len=%d", len(prompt))
    else:
        logger.info("[AUDIT] prompt=%.200s", redact_sensitive_text(prompt, session_dir))
    if is_dangerous(prompt):
        logger.warning("[AUDIT] dangerous keyword in prompt")

    first = is_first_message(session_dir, backend="agy")

    # Build command: agy --no-server [--model X] [--effort Y] [--mode Z] [--add-dir W ...] [-c] -p <prompt>
    # --no-server 禁用后台共享 language server，杜绝内存 TokenSource 跨会话缓存旧凭据
    # --dangerously-skip-permissions 保留：可信小圈子用户需 agy 能自动调工具，风险由服务层(root)+输入来源(可信用户)承担
    # NOTE: effort 归并进已知家族的模型名后缀（canonical_agy_model 白名单）；
    #       未知模型不造后缀、effort 不落 flag（canonical_agy_model 已 warn）。
    #       例外：无 model 只设 effort（如存量 prefs.json 仅含 effort）时透传 --effort，
    #       由 agy 作用于其会话默认模型——这是 effort-only 唯一的可达路径。
    cmd = [config.agy_binary_path, "--no-server", "--dangerously-skip-permissions"]
    prefs = load_prefs()
    model = canonical_agy_model(prefs.get("model"), prefs.get("effort"))
    if model:
        cmd += ["--model", model]
    elif prefs.get("effort"):
        e = prefs["effort"].strip().lower()
        if e in ("low", "medium", "high", "xhigh", "max"):
            cmd += ["--effort", e]
        else:
            logger.warning(
                "Ignoring unrecognized agy effort %r (no model set)",
                prefs["effort"],
            )
    if prefs.get("mode"):
        cmd += ["--mode", prefs["mode"]]
    valid_add_dirs = []
    for d in (prefs.get("add_dirs", []) or [])[:MAX_ADD_DIRS]:
        if not d:
            continue
        ok, resolved = validate_add_dir(d)
        if ok:
            valid_add_dirs.append(resolved)
            cmd += ["--add-dir", resolved]
        else:
            logger.warning("Skipping disallowed add_dir: %s (%s)", d, resolved)

    safe_prompt = _sanitize_prompt_at_paths(
        prompt, session_dir, extra_roots=valid_add_dirs
    )
    def _build_rp_prompt(pre_state: dict | None) -> str:
        if not rp_data_dir:
            return safe_prompt
        wrapped = tavern_rp.wrap_rp_prompt(
            safe_prompt,
            (pre_state or {}).get("layoutGuide", ""),
        )
        if len(wrapped.encode("utf-8", errors="replace")) <= _MAX_ARG_BYTES:
            return wrapped
        return safe_prompt

    effective_prompt = _build_rp_prompt(rp_pre_state)

    # 内联媒体预算超限自动新会话重试的 argv：在追加 -c 之前构造，确保重试
    # 不含 -c（全新会话），同时保留 --model/--effort/--mode/--add-dir 与
    # 原始 prompt/附件 @路径。
    fresh_base_cmd = list(cmd)
    fresh_cmd = fresh_base_cmd + ["-p", effective_prompt]

    if first:
        logger.info("First message, running: agy -p ...")
    else:
        cmd += ["-c"]
        logger.info("Continuing conversation, running: agy -c -p ...")

    cmd += ["-p", effective_prompt]

    # 执行前快照 session_dir（仅限单用户会话目录，绝不碰共享 scratch），
    # 用于成功退出后的产物回退扫描。
    snapshot_before = await asyncio.to_thread(_snapshot_regular_files, [session_dir])

    process = None
    try:
        env = sanitize_env(session_dir)
        env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
        if rp_data_dir:
            env["TAVERN_DATA_DIR"] = rp_data_dir
            node_opts = env.get("NODE_OPTIONS", "").strip()
            if not re.search(r"(?:^|\s)--max[-_]old[-_]space[-_]size(?:=|\s+)\d+", node_opts):
                env["NODE_OPTIONS"] = (node_opts + " --max-old-space-size=192").strip()
        env["PAGER"] = "cat"
        env["CI"] = "true"
        env["NONINTERACTIVE"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        process = await asyncio.create_subprocess_exec(

            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=session_dir,
            env=env,
            preexec_fn=os.setsid if hasattr(os, "setsid") else None,
        )

        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            process.communicate(),
            timeout=float(timeout),
        )

        stdout_text = stdout_bytes.decode("utf-8", errors="replace").strip()
        stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()

        # A: Extract artifacts from raw stdout (before clean_output!).
        # Allowed roots: per-user session_dir + shared agy scratch +
        # validated --add-dir roots. Never scan the shared scratch dir.
        _art_roots = ([config.agy_scratch_dir] if config.agy_scratch_dir else []) + valid_add_dirs
        def _extract_and_filter(text):
            return [
                (n, p)
                for n, p in extract_artifacts(
                    text, session_dir=session_dir, allowed_roots=_art_roots
                )
                if not is_sensitive_artifact_path(p, session_dir)
            ]
        artifacts = await asyncio.to_thread(_extract_and_filter, stdout_text)

        # Clean display text
        cleaned = clean_output(stdout_text)
        display = cleaned or EMPTY_REPLY

        # Strip file link targets / bare file:/// URIs from display so
        # server paths never leak to WeChat users (shared with dsh).
        display = _strip_file_links(display)
        if cleaned and display:
            display = redact_sensitive_text(display, session_dir=session_dir)

        if process.returncode != 0:
            safe_stderr = redact_sensitive_text(stderr_text, session_dir=session_dir)
            logger.warning(
                "agy exited with code %s: %.200s",
                process.returncode,
                safe_stderr,
            )
            # Claude third-party quota exhausted: auto-fallback to the
            # default agy model exactly once (only for a Claude model, so we
            # never loop on an already-default reply).
            if (
                model
                and model.lower().startswith("claude")
                and _classify_cli_error(stderr_text, backend="agy") == "third_party_quota"
            ):
                fb = await _run_agy_default_model_fallback(
                    cmd,
                    env=env,
                    session_dir=session_dir,
                    timeout=timeout,
                    snapshot_before=snapshot_before,
                    t0=t0,
                    first=first,
                    extract_and_filter=_extract_and_filter,
                )
                if fb is not None:
                    if fb.ok:
                        # Only commit the default-model switch after the
                        # fallback really produced a normal reply; a failed or
                        # empty fallback must keep the user's preferences.
                        update_active_prefs(model="", effort="")
                        notice = format_notice(
                            "已自动切换至默认模型",
                            f"原模型 `{format_model_label(model)}` 配额已用尽，已自动切回默认模型完成本次回答（配额恢复后可用 `/model` 切回）。",
                        )
                        if rp_notices is not None:
                            rp_notices.append(notice)
                        return replace(fb, text=notice + "\n\n" + fb.text)
                    # Runtime-audit fix: the fallback failed AND its stderr
                    # hit the inline-media budget on a continuation turn --
                    # the old session is over the cap no matter which model
                    # answers. Retry ONCE in a brand-new session (fresh_cmd
                    # carries no -c); never loop. Reap the first-round group
                    # as well as the fallback group before detaching it from
                    # the outer handlers (communicate only reaps the root).
                    # C-gate fix: the exhausted Claude model is exactly the
                    # one over the cap, so the retry must NOT reuse the
                    # Claude --model/--effort argv -- strip them (prompt kept,
                    # no -c) and run on the agy default model instead.
                    if not first and _is_inline_media_budget_exceeded(
                        getattr(fb, "raw_error", "") or ""
                    ):
                        logger.warning(
                            "agy inline media budget exceeded in quota "
                            "fallback; retrying once in a fresh session "
                            "with the default model"
                        )
                        await terminate_process(process, graceful=False, pgid=process.pid)
                        process = None
                        if not _validate_agy_dir_ancestors(antigravity_dir, session_dir):
                            logger.error(
                                "agy gemini dir failed verification before quota-fallback fresh retry; refusing to run"
                            )
                            return _agy_env_init_error_result()
                        clear_initialized(session_dir, backend="agy")
                        retry_fresh_cmd = fresh_cmd
                        if rp_data_dir:
                            prepared = await tavern_rp.prepare_rp_turn(session_dir, first_agy_turn=True)
                            if not prepared.get("ok"):
                                return _rp_prepare_failure_result(prepared)
                            if rp_pre_state is not None:
                                rp_pre_state.clear()
                                rp_pre_state.update(prepared)
                            retry_fresh_cmd = fresh_base_cmd + ["-p", _build_rp_prompt(prepared)]
                        res = await _run_agy_fresh_session_retry(
                            _strip_model_effort_args(retry_fresh_cmd),
                            env=env,
                            session_dir=session_dir,
                            timeout=timeout,
                            first_stderr=getattr(fb, "raw_error", "") or safe_stderr,
                            model="",
                            extract_and_filter=_extract_and_filter,
                            extra_notice=format_notice(
                                "已自动切换至默认模型",
                                f"原模型 `{format_model_label(model)}` 配额已用尽，已自动切回默认模型完成本次回答（配额恢复后可用 `/model` 切回）。",
                            ),
                            out_notices=rp_notices,
                        )
                        # Same commit rule as the plain fallback: only a real
                        # reply persists the default-model switch; a failed or
                        # empty fresh retry keeps the user's preferences.
                        if res.ok:
                            update_active_prefs(model="", effort="")
                        return res
                    return fb
            # Inline-media budget exceeded (real agy 1.5.31 wording): the old
            # session's accumulated media is over the inline cap, so continuing
            # with -c can never succeed. Retry ONCE in a brand-new session
            # (fresh_cmd carries no -c), preserving --model/--effort/--mode/
            # --add-dir and the original prompt / attachment @paths. Only for
            # continuation turns (first=True has no old session to reset), and
            # even when the first round emitted stdout.
            if not first and _is_inline_media_budget_exceeded(stderr_text):
                logger.warning(
                    "agy inline media budget exceeded; "
                    "retrying once in a fresh session"
                )
                # Reap the first-round process group before retrying (Linux
                # preexec_fn=os.setsid -> pgid == first-round pid), then detach
                # from the outer handlers' reaping via process=None.
                await terminate_process(process, graceful=False, pgid=process.pid)
                process = None
                if not _validate_agy_dir_ancestors(antigravity_dir, session_dir):
                    logger.error(
                        "agy gemini dir failed verification before fresh-session retry; refusing to run"
                    )
                    return _agy_env_init_error_result(model=model)
                # Drop ONLY the agy initialized flag: old history, attachments,
                # prefs.json, mode and other-backend .initialized.* stay.
                clear_initialized(session_dir, backend="agy")
                retry_fresh_cmd = fresh_cmd
                if rp_data_dir:
                    prepared = await tavern_rp.prepare_rp_turn(session_dir, first_agy_turn=True)
                    if not prepared.get("ok"):
                        return _rp_prepare_failure_result(prepared)
                    if rp_pre_state is not None:
                        rp_pre_state.clear()
                        rp_pre_state.update(prepared)
                    retry_fresh_cmd = fresh_base_cmd + ["-p", _build_rp_prompt(prepared)]
                return await _run_agy_fresh_session_retry(
                    retry_fresh_cmd,
                    env=env,
                    session_dir=session_dir,
                    timeout=timeout,
                    first_stderr=safe_stderr,
                    model=model,
                    extract_and_filter=_extract_and_filter,
                    out_notices=rp_notices,
                )
            if not stdout_text and stderr_text:
                err_kind = _is_transient_stream_error(stderr_text)
                if err_kind:
                    logger.warning(
                        "Transient stream error (%s) detected, retrying once automatically",
                        err_kind,
                    )
                    if not _validate_agy_dir_ancestors(antigravity_dir, session_dir):
                        logger.error(
                            "agy gemini dir failed verification before transient-stream retry; refusing to run"
                        )
                        return _agy_env_init_error_result(model=model)
                    if err_kind == "stream":
                        await asyncio.sleep(3)
                        if not _validate_agy_dir_ancestors(antigravity_dir, session_dir):
                            logger.error(
                                "agy gemini dir failed verification after stream retry backoff; refusing to run"
                            )
                            return _agy_env_init_error_result(model=model)
                    retry_process = await asyncio.create_subprocess_exec(
                        *cmd,
                        stdin=asyncio.subprocess.DEVNULL,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        cwd=session_dir,
                        env=env,
                        preexec_fn=os.setsid if hasattr(os, "setsid") else None,
                    )
                    try:
                        r_stdout, r_stderr = await asyncio.wait_for(
                            retry_process.communicate(),
                            timeout=float(timeout),
                        )
                    except asyncio.TimeoutError:
                        # 重试进程也必须回收，否则超时后成为孤儿进程
                        logger.warning(
                            "agy retry timed out after %ss, terminating retry process",
                            timeout,
                        )
                        await terminate_process(retry_process, graceful=True)
                        if err_kind == "cascade":
                            return RunResult(
                                text=format_error(
                                    "模型响应超时",
                                    "模型响应超时，自动重试仍超时。请稍后重试或简化指令。",
                                ),
                                status=RunStatus.TIMEOUT,
                                error_category=ErrorCategory.CASCADE_TIMEOUT,
                                backend="agy", model=model,
                            )
                        return build_cli_error_result(
                            safe_stderr, backend="agy", model=model
                        )
                    except (asyncio.CancelledError, Exception):
                        await terminate_process(retry_process, graceful=False)
                        raise
                    r_stdout_text = r_stdout.decode("utf-8", errors="replace").strip()
                    r_stderr_text = r_stderr.decode("utf-8", errors="replace").strip()
                    # Runtime-audit fix: the retry round itself hit the
                    # inline-media budget -- the old session is still over the
                    # cap, so even non-empty stdout is NOT a success reply.
                    # Retry ONCE in a brand-new session (fresh_cmd carries no
                    # -c); never loop. Reap both the retry and first-round
                    # process groups before detaching from the outer handlers.
                    # C-gate fix: only a FAILED retry round (rc != 0) may be
                    # short-circuited -- a rc==0 retry with a real answer must
                    # never be discarded just because its stderr happens to
                    # contain the budget wording.
                    if (not first and retry_process.returncode != 0
                            and _is_inline_media_budget_exceeded(r_stderr_text)):
                        logger.warning(
                            "agy inline media budget exceeded in retry round; "
                            "retrying once in a fresh session"
                        )
                        await terminate_process(
                            retry_process, graceful=False, pgid=retry_process.pid
                        )
                        await terminate_process(process, graceful=False, pgid=process.pid)
                        process = None
                        if not _validate_agy_dir_ancestors(antigravity_dir, session_dir):
                            logger.error(
                                "agy gemini dir failed verification before post-retry fresh session; refusing to run"
                            )
                            return _agy_env_init_error_result(model=model)
                        clear_initialized(session_dir, backend="agy")
                        retry_fresh_cmd = fresh_cmd
                        if rp_data_dir:
                            prepared = await tavern_rp.prepare_rp_turn(session_dir, first_agy_turn=True)
                            if not prepared.get("ok"):
                                return _rp_prepare_failure_result(prepared)
                            if rp_pre_state is not None:
                                rp_pre_state.clear()
                                rp_pre_state.update(prepared)
                            retry_fresh_cmd = fresh_base_cmd + ["-p", _build_rp_prompt(prepared)]
                        return await _run_agy_fresh_session_retry(
                            retry_fresh_cmd,
                            env=env,
                            session_dir=session_dir,
                            timeout=timeout,
                            first_stderr=redact_sensitive_text(r_stderr_text, session_dir=session_dir) or safe_stderr,
                            model=model,
                            extract_and_filter=_extract_and_filter,
                            out_notices=rp_notices,
                        )
                    # Any useful stdout after retry counts as recovered (agy may exit non-zero)
                    if r_stdout_text:
                        r_artifacts = await asyncio.to_thread(
                            _extract_and_filter, r_stdout_text
                        )
                        # 重试进程成功回话：也补扫 session_dir 本轮新增产物。
                        r_extra = await asyncio.to_thread(
                            collect_session_fallback_artifacts,
                            session_dir, snapshot_before, t0, ARTIFACT_FALLBACK_EXTENSIONS,
                        )
                        if r_extra:
                            r_artifacts = merge_artifact_groups(r_artifacts, r_extra)
                        r_cleaned = clean_output(r_stdout_text)
                        r_display = _strip_file_links(r_cleaned or EMPTY_REPLY)
                        if r_cleaned and r_display:
                            r_display = redact_sensitive_text(r_display, session_dir=session_dir)
                        if r_cleaned and first:
                            mark_initialized(session_dir, backend="agy")
                        return RunResult(
                            text=r_display, artifacts=r_artifacts,
                            status=RunStatus.OK if r_cleaned else RunStatus.EMPTY,
                            backend="agy", model=model, continued=not first,
                        )
                    if err_kind == "cascade":
                        return RunResult(
                            text=format_error(
                                "模型响应超时",
                                "模型响应超时，自动重试仍失败。请稍后重试或简化指令。",
                            ),
                            status=RunStatus.TIMEOUT,
                            error_category=ErrorCategory.CASCADE_TIMEOUT,
                            backend="agy", model=model,
                        )
                    safe_r_stderr = redact_sensitive_text(r_stderr_text, session_dir=session_dir)
                    return build_cli_error_result(
                        safe_r_stderr or safe_stderr, backend="agy", model=model
                    )
                return build_cli_error_result(
                    safe_stderr, backend="agy", model=model
                )
            # Non-zero exit: never treat raw stdout as a normal success reply,
            # but preserve any valid non-sensitive artifacts already emitted.
            safe_stdout = redact_sensitive_text(stdout_text, session_dir=session_dir)
            raw = safe_stderr or safe_stdout or display or "process exited abnormally"
            return build_cli_error_result(
                raw, backend="agy", model=model, artifacts=artifacts
            )

        # Success path only — construct status from cleaned stdout, not cards.
        if cleaned and first:
            mark_initialized(session_dir, backend="agy")

        # B: 成功退出后回退扫描——只扫本用户 session_dir（绝不扫共享
        # config.agy_scratch_dir），把本轮新增/mtime 变新且扩展名在白名单
        # 的文件按 realpath 去重合并进 artifacts。
        extra = await asyncio.to_thread(
            collect_session_fallback_artifacts,
            session_dir, snapshot_before, t0, ARTIFACT_FALLBACK_EXTENSIONS,
        )
        if extra:
            before = len(artifacts)
            artifacts = merge_artifact_groups(artifacts, extra)
            added = len(artifacts) - before
            if added:
                logger.info("Fallback scan collected %d additional agy artifacts", added)

        elapsed = time.time() - t0
        logger.info(
            "agy done: elapsed=%.1fs artifacts=%d output=%d chars",
            elapsed, len(artifacts), len(display),
        )
        return RunResult(
            text=display, artifacts=artifacts,
            status=RunStatus.OK if cleaned else RunStatus.EMPTY,
            backend="agy", model=model, elapsed_s=time.time() - t0,
            continued=not first,
        )

    except asyncio.TimeoutError:
        logger.warning("agy execution timed out after %ss", timeout)
        await terminate_process(process, graceful=True)
        return build_timeout_result(timeout, backend="agy")

    except asyncio.CancelledError:
        # 任务被取消（如重登录前排空）：必须杀掉子进程再传递取消
        await terminate_process(process, graceful=False)
        raise

    except FileNotFoundError as e:
        await terminate_process(process, graceful=False)
        if _is_cli_binary_missing(e, config.agy_binary_path):
            logger.error("CLI binary not found for %s: %s", "agy", e)
            return RunResult(
                text=format_cli_error("command not found", backend="agy", model=model),
                status=RunStatus.ERROR, error_category=ErrorCategory.COMMAND_NOT_FOUND,
                backend="agy", model=model,
            )
        logger.exception("Unexpected error running agy: %s", e)
        return RunResult(
            text=format_error(
                "执行出错",
                "这次没处理好，请稍后再试；若一直失败，请到服务器检查登录态与配置。",
            ),
            status=RunStatus.ERROR, error_category=ErrorCategory.ENV_INIT,
            backend="agy", model=model,
        )

    except Exception as e:
        logger.exception("Unexpected error running agy: %s", e)
        await terminate_process(process, graceful=False)
        return RunResult(
            text=format_error(
                "执行出错",
                "这次没处理好，请稍后再试；若一直失败，请到服务器检查登录态与配置。",
            ),
            status=RunStatus.ERROR, error_category=ErrorCategory.ENV_INIT,
            backend="agy", model=model,
        )

    finally:
        await _promote_session_agy_auth_async(antigravity_dir)


# ---------------------------------------------------------------------------
# Slash command support — per-user preference persistence & command dispatch
# ---------------------------------------------------------------------------


async def _run_agy_subcommand(subcmd_args: list) -> RunResult:
    """Run an agy subcommand (e.g., 'models', 'agents') and return cleaned output.

    Timeout is fixed at 30 seconds.
    Uses per-user session isolation matching run_agy.
    """
    session_dir = await _ensure_gemini_dir_async()
    antigravity_dir = os.path.join(session_dir, ".gemini", "antigravity-cli")
    if not _validate_agy_dir_ancestors(antigravity_dir, session_dir):
        logger.error("agy gemini dir failed verification; refusing to run subcommand")
        return _agy_env_init_error_result()
    cmd = [config.agy_binary_path] + subcmd_args
    process = None
    try:
        env = sanitize_env(session_dir)
        env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=session_dir,
            env=env,
            preexec_fn=os.setsid if hasattr(os, "setsid") else None,
        )
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            process.communicate(), timeout=30.0
        )
        stdout_text = stdout_bytes.decode("utf-8", errors="replace").strip()
        stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()

        if process.returncode != 0:
            logger.warning(
                "agy %s exited with code %s",
                " ".join(subcmd_args),
                process.returncode,
            )
            safe_err = redact_sensitive_text(
                stderr_text or stdout_text, session_dir=session_dir
            )
            return build_cli_error_result(
                safe_err or "终端指令执行失败",
                backend="agy",
            )

        cleaned = clean_output(stdout_text)
        if not cleaned:
            return RunResult(text=EMPTY_REPLY, status=RunStatus.EMPTY, backend="agy")
        cleaned = redact_sensitive_text(cleaned, session_dir=session_dir)
        return RunResult(text=cleaned, status=RunStatus.OK, backend="agy")

    except asyncio.TimeoutError:
        await terminate_process(process, graceful=True)
        return build_timeout_result(30, backend="agy")
    except asyncio.CancelledError:
        await terminate_process(process, graceful=False)
        raise
    except FileNotFoundError as e:
        await terminate_process(process, graceful=False)
        if _is_cli_binary_missing(e, config.agy_binary_path):
            logger.error("CLI binary not found for %s: %s", "agy", e)
            return RunResult(
                text=format_cli_error("command not found", backend="agy"),
                status=RunStatus.ERROR, error_category=ErrorCategory.COMMAND_NOT_FOUND,
                backend="agy",
            )
        logger.exception("Subcommand error: %s", e)
        return RunResult(
            text=format_error("执行出错", "命令执行失败，请稍后重试。"),
            status=RunStatus.ERROR, error_category=ErrorCategory.ENV_INIT,
            backend="agy",
        )
    except Exception as e:
        logger.exception("Subcommand error: %s", e)
        await terminate_process(process, graceful=False)
        return RunResult(
            text=format_error("执行出错", "命令执行失败，请稍后重试。"),
            status=RunStatus.ERROR, error_category=ErrorCategory.ENV_INIT,
            backend="agy",
        )
    finally:
        await _promote_session_agy_auth_async(antigravity_dir)


def _cmd_help() -> str:
    """Build /help response listing all supported slash commands."""
    lines = [
        format_info('wechatbridge 支持指令 (agy)'),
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
        "- `/add-dir <路径>` — 添加工作目录（`clear` 清空，无参查看当前列表）",
        "- `/agents` — 查看可用助手",
        "",
        "**扩展工具 & 子助手**",
        "- `/mcp` — 扩展工具使用说明",
        "- `/agent <名称> <任务>` — 调用子助手执行任务",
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
        "提示：其他 `/` 指令（如 `/goal`、`/grill-me`、`/schedule` 等）会直接交给助手处理。",
    ]
    return "\n".join(lines)


def handle_persona(args: str) -> str:
    """Handle /persona command: set, show, clear, reset per-user GEMINI.md.

    Subcommands:
      set <content>  — write content as user's persona document
      <content>      — same as set (no subcommand)
      show           — display current persona content
      clear          — delete persona, restore default
      reset          — re-copy global GEMINI.md, overwriting local
    """
    session_dir = get_session_dir()
    gemini_dir = os.path.join(session_dir, ".gemini")
    gemini_path = os.path.join(gemini_dir, "GEMINI.md")

    parts = args.strip().split(maxsplit=1)
    subcmd = parts[0].lower() if parts else ""
    rest = parts[1] if len(parts) > 1 else ""

    # set or implicit content
    if subcmd == "set" and rest:
        os.makedirs(gemini_dir, exist_ok=True)
        try:
            _write_persona_atomic(gemini_path, rest.encode("utf-8"))
            return format_ok('人格文档已更新')
        except OSError as e:
            logger.error("Failed to write persona: %s", e)
            return format_error('写入人格文档失败')
    elif subcmd and subcmd not in ("show", "clear", "reset", "set"):
        # No subcommand → treat whole args as content
        os.makedirs(gemini_dir, exist_ok=True)
        try:
            _write_persona_atomic(gemini_path, args.strip().encode("utf-8"))
            return format_ok('人格文档已更新')
        except OSError as e:
            logger.error("Failed to write persona: %s", e)
            return format_error('写入人格文档失败')

    # show
    if subcmd == "show":
        if not os.path.exists(gemini_path):
            return "（未设置人格文档）"
        try:
            with open(gemini_path, "r", encoding="utf-8") as f:
                val = f.read()
            if len(val) > 1500:
                val = val[:1500] + "\n\n（已截断至前1500字符）"
            return val or "（空文档）"
        except OSError as e:
            logger.error("Failed to read persona: %s", e)
            return format_error('读取人格文档失败')

    # clear
    if subcmd == "clear":
        if os.path.exists(gemini_path):
            try:
                os.remove(gemini_path)
                return format_ok('人格文档已清除')
            except OSError as e:
                logger.error("Failed to clear persona: %s", e)
                return format_error('清除人格文档失败')
        return format_info('本就无人格文档')

    # reset
    if subcmd == "reset":
        # agy standard persona file path, managed by agy CLI
        agents_src = os.path.expanduser("~/.gemini/GEMINI.md")
        if not os.path.exists(agents_src):
            return format_error('全局默认人格文档不存在')
        os.makedirs(gemini_dir, exist_ok=True)
        try:
            with open(agents_src, "rb") as f:
                _write_persona_atomic(gemini_path, f.read())
            return format_ok('人格已重置为全局默认')
        except OSError as e:
            logger.error("Failed to reset persona: %s", e)
            return format_error('重置人格文档失败')

    # empty args
    return format_info('/persona 用法', '- `/persona <内容>` 设置\n- `/persona show` 查看\n- `/persona clear` 清除\n- `/persona reset` 重置默认')


def _cmd_clear() -> str:
    """Handle /clear or /new: delete .initialized flag to start fresh and reset sticky plan mode."""
    session_dir = get_session_dir()
    clear_initialized(session_dir, backend="agy")
    prefs_path = os.path.join(session_dir, "prefs.json")
    if os.path.exists(prefs_path):
        prefs = load_prefs()
        if prefs.get("mode"):
            update_active_prefs(mode="")
    return format_ok('对话已重置')


_OFF_ARGS = frozenset({"off", "0", "false", "no", "normal", "default", "reset", "clear", "agent"})


def _cmd_planning(args: str = "") -> str:
    """Handle /planning [on|off]: set mode=plan or toggle off (scoped to current backend)."""
    sub = (args or "").strip().lower()
    prefs = load_prefs()
    if sub in _OFF_ARGS or (not sub and prefs.get("mode") == "plan"):
        update_active_prefs(mode="")
        return format_switch_ok('已关闭规划模式', 'agy', format_model_label(prefs.get('model', '')))
    update_active_prefs(mode="plan")
    return format_switch_ok('已开启规划模式', 'agy', format_model_label(prefs.get('model', '')))


def _cmd_add_dir(args: str) -> str:
    """Handle /add-dir <path>: add path to add_dirs list (dedup, validated, capped).

    ``/add-dir`` with no args shows the current list plus usage;
    ``/add-dir clear`` empties the stored list.
    """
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
            return format_error(f"工作目录数量已达上限 ({MAX_ADD_DIRS})")
        dirs.append(resolved)
        prefs["add_dirs"] = dirs
        save_prefs(prefs)
    return format_ok('已添加工作目录', f'```\n{resolved}\n```')


def _parse_agy_model_ids(output: str) -> list[str]:
    """Extract canonical model IDs from ``agy models`` output.

    ``agy models`` outputs ``<model_id>\\t<Display Name>`` per line (e.g.
    ``gemini-4-argon-high\\tGemini 4 Argon (High)``). Strip the display column
    and any status/banner lines so only valid model slugs are returned.
    """
    models: list[str] = []
    for raw_line in (output or "").split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        if line.lower().startswith(("fetching available models", "available models", "error:")):
            continue
        model_id = line.split("\t", 1)[0].strip()
        if model_id and " " not in model_id:
            models.append(model_id)
    return models


async def _cmd_model(args: str) -> str:
    """Handle /model <name>: validate against agy models list, then save.

    Matching order:
      1. Exact match against a model name
      2. Prefix match (name is a prefix of one or more model names → first hit)
    """
    name = args.strip()
    if not name:
        prefs = load_prefs()
        model_label = format_model_label(prefs.get("model", ""))
        return format_info(
            "当前模型",
            f"`{model_label}`\n\n用 `/models` 查看可用模型，`/model <名称>` 切换。",
        )

    sub = await _run_agy_subcommand(["models"])
    if not sub.ok:
        return format_error('无法获取模型列表')

    output = sub.text
    models = _parse_agy_model_ids(output)

    # Exact match
    if name in models:
        # agy only passes bare --effort when no model is set; clear any legacy
        # stored effort on explicit /model switch so it neither warns against a
        # suffixed/unknown model nor silently folds onto a bare family alias.
        update_active_prefs(model=name, effort="")
        return format_ok('模型已切换', f'agy / `{format_model_label(name)}`', inline=True)

    # Prefix match
    prefix_matches = [m for m in models if m.startswith(name)]
    if prefix_matches:
        matched = prefix_matches[0]
        update_active_prefs(model=matched, effort="")
        return format_ok('模型已切换', f'agy / `{format_model_label(matched)}`', inline=True)

    return format_error('模型不存在', f'`{format_model_label(name)}`')


async def handle_slash_command(text: str) -> str | None:
    """Handle /-slash commands from WeChat messages.

    Parses the first whitespace-separated token as the command (lowercased),
    and the remainder as arguments.

    Classification:
      A — implemented in wechatbridge (model, clear, fast, planning, add-dir, etc.)
      B — dangerous (exit, quit, logout) → rejected with error message
      C — TUI panels (config, settings, context, ...) → inform not supported on WeChat
      D — passthrough to agy → returns None, caller runs run_agy() normally

    Returns:
        str: reply message for A/B/C classes
        None: for D class — the caller should pass the original text to run_agy()
    """
    # Parse: first whitespace token = cmd, rest = args
    parts = text.strip().split(maxsplit=1)
    cmd = parts[0].lower() if parts else text.lower()
    args = parts[1] if len(parts) > 1 else ""

    # --- B class: dangerous / rejected ---
    B_CMDS = frozenset({"/exit", "/quit", "/logout"})
    if cmd in B_CMDS:
        return (
            format_error('该指令在微信端禁用')
        )

    # --- C class: TUI panels (not supported on WeChat) ---
    C_CMDS = frozenset({
        "/config", "/settings", "/context", "/diff", "/artifact", "/tasks",
        "/hooks", "/keybindings", "/permissions", "/statusline",
        "/copy", "/open", "/rename", "/fork", "/branch", "/rewind", "/undo",
        "/resume", "/switch", "/conversation", "/title", "/feedback",
        "/usage", "/quota", "/credits", "/skills",
    })
    if cmd in C_CMDS:
        return (
            format_warn('微信端不支持', f'`{cmd}`')
        )

    # --- A class: implemented commands ---
    if cmd == "/help":
        return _cmd_help()

    if cmd in ("/clear", "/new"):
        return _cmd_clear()

    if cmd == "/planning":
        return _cmd_planning(args)

    if cmd == "/model":
        return await _cmd_model(args)

    if cmd == "/add-dir":
        return _cmd_add_dir(args)

    if cmd == "/agents":
        sub = await _run_agy_subcommand(["agents"])
        if sub.failed:
            return sub.text
        if sub.is_empty or sub.text.strip() in ("Available agents:", "Available agents"):
            return "**可用助手**\n\n（当前没有自定义助手。）"
        return sub.text

    if cmd == "/models":
        sub = await _run_agy_subcommand(["models"])
        if not sub.ok:
            return sub.text
        models = _parse_agy_model_ids(sub.text)
        if models:
            listing = "\n".join(f"- `{format_model_label(m)}`" for m in models)
            return format_info('agy 可用模型', f'{listing}\n\n用 `/model <名称>` 切换（支持前缀匹配）。')
        return format_info('agy 可用模型', '未能从输出中解析出可用模型列表，请在服务器运行 `agy models` 查看。')

    if cmd == "/persona":
        return handle_persona(args)

    # --- MCP & Subagent ---
    if cmd == "/mcp":
        if not config.enable_mcp:
            return format_info('该功能已禁用')
        return (
            format_info('扩展工具说明', '可以直接用自然语言让助手调用已配置的扩展工具（如代码检索等）。\n\n示例：\n> 用 codegraph 的 search 搜一下 router\n> 帮我查一下这个项目里 xxx 怎么实现的')
        )

    # /agent 已上移到 main.py 统一处理（必须经过危险确认门，不能再绕过）

    # --- D class: passthrough to agy (return None so caller runs run_agy) ---
    return None
