"""L1 process-management primitives (Unix process groups, CLI binary detection)."""

from __future__ import annotations

import asyncio
import os
import signal

import logging
logger = logging.getLogger("wechatbridge.runner.proc")


def _process_group_alive(pgid: int) -> bool:
    """True if at least one member of process group *pgid* still exists."""
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True


async def terminate_process(
    process, graceful: bool = True, pgid: int | None = None
) -> None:
    """Terminate a subprocess with Unix process-group or Windows direct kill.

    graceful: SIGTERM → 2s wait → SIGKILL (Unix); kill() (Windows).
    Non-graceful: SIGKILL immediately (Unix); kill() (Windows).

    *pgid* (optional): the pre-recorded process-group id captured at spawn
    time (``start_new_session=True`` → pgid == child pid). When given, the
    group is signalled even after the root process has already exited — a
    background child that survived its parent (ignored SIGTERM, detached
    stdio) would otherwise keep running with no waitable handle. Group
    liveness is checked via ``killpg(pgid, 0)`` so the escalation to
    SIGKILL depends on remaining members, not only on the root's
    returncode.

    The enhanced whole-group wait/escalation applies ONLY on this explicit
    *pgid* path (pig). With ``pgid=None`` the behaviour is exactly the
    pre-pig baseline: derive the group via ``os.getpgid``, wait only on
    the root's returncode, escalate to SIGKILL only when the root is
    still running — agy/codex/dsh/grok callers are untouched.
    """
    pid = getattr(process, "pid", None) if process is not None else None
    if not process or not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return
    try:
        if hasattr(os, "getpgid") and hasattr(os, "killpg"):
            if pgid is None:
                # Baseline semantics for the four legacy backends.
                pgid = os.getpgid(process.pid)
                if graceful:
                    os.killpg(pgid, signal.SIGTERM)
                    logger.info(
                        "Sent SIGTERM to process group %s for graceful lock release",
                        pgid,
                    )
                    for _ in range(20):
                        if process.returncode is not None:
                            break
                        await asyncio.sleep(0.1)
                    if process.returncode is None:
                        os.killpg(pgid, signal.SIGKILL)
                        logger.info(
                            "Sent SIGKILL to process group %s after grace period",
                            pgid,
                        )
                else:
                    os.killpg(pgid, signal.SIGKILL)
            elif graceful:
                try:
                    os.killpg(pgid, signal.SIGTERM)
                    logger.info(
                        "Sent SIGTERM to process group %s for graceful lock release",
                        pgid,
                    )
                except ProcessLookupError:
                    pass
                for _ in range(20):
                    if process.returncode is not None and not _process_group_alive(pgid):
                        break
                    await asyncio.sleep(0.1)
                if process.returncode is None or _process_group_alive(pgid):
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                        logger.info(
                            "Sent SIGKILL to process group %s after grace period",
                            pgid,
                        )
                    except ProcessLookupError:
                        pass
            else:
                # Non-graceful: unconditional group SIGKILL — the root may
                # already be reaped while background children linger.
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        else:
            # Windows: no process groups, kill directly
            process.kill()
            logger.info("Killed process %s directly (non-Unix)", process.pid)
    except (ProcessLookupError, PermissionError, OSError) as e:
        logger.warning("Failed to terminate process: %s", e)
    try:
        await process.wait()
    except Exception:
        pass


def _is_cli_binary_missing(exc: BaseException, cmd0: str) -> bool:
    """True when *exc* is the ENOENT raised because the CLI binary itself is
    missing — as opposed to cwd/session_dir or any other path inside the try.

    ``asyncio.create_subprocess_exec`` sets ``FileNotFoundError.filename`` to
    the offending path; anything that does not resolve to ``cmd0`` must fall
    through to the generic error branch instead of telling the user the
    assistant is not installed.
    """
    fname = getattr(exc, "filename", None)
    if not fname or not cmd0:
        return False
    try:
        return os.path.abspath(os.fspath(fname)) == os.path.abspath(cmd0)
    except (TypeError, ValueError, OSError):
        return False
