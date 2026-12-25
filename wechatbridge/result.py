"""Zero-dependency structured result protocol for CLI backends.

This is L0 in the refactor DAG: it imports nothing from the package and is
imported by every backend, ``runner_common`` and ``main``.  The goal is to
decouple production control flow (throttle retry, quota policy, initialized
flags) from user-facing copy (emoji cards, Chinese titles): code must branch
on :class:`RunStatus` / :class:`ErrorCategory`, never on rendered text.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from enum import Enum


class RunStatus(str, Enum):
    """Outcome category of a single backend run.

    ``str`` inheritance keeps every legacy string comparison working while
    giving production control flow a stable, text-independent enum to branch
    on.
    """

    OK = "ok"
    EMPTY = "empty"
    THROTTLE = "throttle"
    QUOTA = "quota"
    TIMEOUT = "timeout"
    ERROR = "error"

    def __str__(self) -> str:
        return self.value


class ErrorCategory(str, Enum):
    """Normalized CLI error category.

    The first three are internal bridge categories introduced by the
    structured-result refactor; the remaining values are the historical
    ``_classify_cli_error`` labels.  ``str`` inheritance guarantees
    ``ErrorCategory.AUTH == "auth"`` so legacy string assertions stay intact.
    """

    NONE = ""
    INPUT_INVALID = "input_invalid"
    ENV_INIT = "env_init"

    def __str__(self) -> str:
        # Keep legacy log/format strings like ``category=payload_too_large``
        # instead of ``category=ErrorCategory.PAYLOAD_TOO_LARGE``.
        return self.value

    PAYLOAD_TOO_LARGE = "payload_too_large"
    CONTEXT_TOO_LARGE = "context_too_large"
    INVALID_ARGUMENT = "invalid_argument"
    AUTH = "auth"
    ACCOUNT_VERIFY = "account_verify"
    THIRD_PARTY_QUOTA = "third_party_quota"
    QUOTA = "quota"
    RESOURCE_EXHAUSTED = "resource_exhausted"
    RATE_LIMIT = "rate_limit"
    BARE_429 = "bare_429"
    AGENT_STREAM_INTERRUPTED = "agent_stream_interrupted"
    NETWORK = "network"
    TIMEOUT = "timeout"
    CASCADE_TIMEOUT = "cascade_timeout"
    PERMISSION = "permission"
    SESSION_NOT_FOUND = "session_not_found"
    MODEL_INVALID = "model_invalid"
    COMMAND_NOT_FOUND = "command_not_found"
    NOT_FOUND = "not_found"
    UNKNOWN = "unknown"


# Internal categories that carry no externally-classified error string.
_INTERNAL_CATEGORIES = frozenset({
    ErrorCategory.NONE,
    ErrorCategory.INPUT_INVALID,
    ErrorCategory.ENV_INIT,
})


def status_for_category(cat: ErrorCategory) -> RunStatus:
    """Map a classified :class:`ErrorCategory` to a :class:`RunStatus`."""
    if cat in (
        ErrorCategory.RESOURCE_EXHAUSTED,
        ErrorCategory.RATE_LIMIT,
        ErrorCategory.BARE_429,
    ):
        return RunStatus.THROTTLE
    if cat in (ErrorCategory.THIRD_PARTY_QUOTA, ErrorCategory.QUOTA):
        return RunStatus.QUOTA
    if cat in (ErrorCategory.TIMEOUT, ErrorCategory.CASCADE_TIMEOUT):
        return RunStatus.TIMEOUT
    if cat is ErrorCategory.NONE:
        return RunStatus.OK
    return RunStatus.ERROR


@dataclass(slots=True, frozen=True)
class RunResult:
    """Structured outcome of one CLI backend run.

    Binary unpacking ``(text, artifacts) = result`` is intentionally retained
    so the 60+ legacy call sites/tests keep working.  Production code must
    NEVER rely on ``bool(result)`` (``__len__`` is always 2) nor on
    ``isinstance(result, tuple)`` (always False) — use ``.ok`` / ``.failed`` /
    ``.is_empty`` or ``is None`` instead.
    """

    text: str
    artifacts: list[tuple[str, str]] = field(default_factory=list)
    status: RunStatus = RunStatus.OK
    error_category: ErrorCategory = ErrorCategory.NONE
    backend: str = ""
    raw_error: str = ""
    model: str = ""
    elapsed_s: float = 0.0
    continued: bool = False
    extra_texts: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.status is RunStatus.OK

    @property
    def is_empty(self) -> bool:
        return self.status is RunStatus.EMPTY

    @property
    def failed(self) -> bool:
        return self.status in (
            RunStatus.THROTTLE,
            RunStatus.QUOTA,
            RunStatus.TIMEOUT,
            RunStatus.ERROR,
        )

    @property
    def upstream_failure_kind(self) -> str | None:
        if self.status is RunStatus.THROTTLE:
            return "throttle"
        if self.status is RunStatus.QUOTA:
            return "quota"
        return None

    def __iter__(self):
        yield self.text
        yield self.artifacts

    def __len__(self) -> int:
        return 2

    def __getitem__(self, index: int):
        return (self.text, self.artifacts)[index]


def coerce_run_result(value, *, backend: str = "") -> RunResult:
    """Normalize a backend return value into a :class:`RunResult`.

    Only a :class:`RunResult` or a legacy 2-tuple ``(text, artifacts)`` is
    accepted.  Any other type raises ``TypeError`` (fail-fast: a mock that
    forgot to set ``return_value`` must not silently become a successful run).
    No string parsing of emoji/titles is ever performed here.
    """
    if isinstance(value, RunResult):
        return value
    if isinstance(value, tuple) and len(value) == 2:
        text, artifacts = value
        return RunResult(
            text=text,
            artifacts=[] if artifacts is None else list(artifacts),
            status=RunStatus.OK,
            backend=backend,
        )
    raise TypeError(f"uncoercible run result: {type(value)!r}")


def resolve_facade_attr(facade_module: str, attr_name: str, local_val, orig_val):
    """Resolve a possibly-monkeypatched symbol across a thin facade boundary.

    Priority:
      1. A patch applied directly to the defining submodule (``local_val``
         differs from the import-time original) wins.
      2. Otherwise a patch applied to the facade module
         (``sys.modules[facade_module].attr_name``) wins.
      3. Otherwise return the import-time original.

    This lets a compatibility facade re-export submodules without breaking
    ``mock.patch("wechatbridge.runner_common.X", ...)`` style tests.
    """
    if local_val is not orig_val:
        return local_val
    facade = sys.modules.get(facade_module)
    if facade is not None:
        patched = facade.__dict__.get(attr_name, orig_val)
        if patched is not orig_val:
            return patched
    return orig_val
