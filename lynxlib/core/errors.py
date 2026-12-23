"""Typed errors and CLI exit codes."""

from __future__ import annotations

from enum import IntEnum

# What a user is told of a failed model call. The provider's own words can name the project behind
# the key; the log and the CLI keep them.
LLM_UNAVAILABLE = "The language model is unavailable; try again later"


class ExitCode(IntEnum):
    OK = 0
    FAILURE = 1
    USAGE = 2
    DISABLED = 3
    NEEDS_REVIEW = 4


class LynxError(Exception):
    """Base error; `code` is a stable machine-readable reason."""

    exit_code: ExitCode = ExitCode.FAILURE
    code: str = "error"
    http_status: int = 500

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        if code:
            self.code = code


class UsageError(LynxError):
    exit_code = ExitCode.USAGE
    code = "usage"
    http_status = 400


class ConfigError(UsageError):
    """A setting is missing or unusable."""

    code = "config"
    http_status = 503  # the server's fault, not the caller's


class ValidationFailed(LynxError):
    code = "invalid"
    http_status = 422


class NotFound(LynxError):
    code = "not_found"
    http_status = 404


class Conflict(LynxError):
    code = "conflict"
    http_status = 409


class Unauthorized(LynxError):
    code = "unauthorized"
    http_status = 401


class Forbidden(LynxError):
    code = "forbidden"
    http_status = 403


class ServiceUnavailable(LynxError):
    code = "unavailable"
    http_status = 503


class TooManyRequests(LynxError):
    code = "rate_limited"
    http_status = 429

    def __init__(self, message: str, *, retry_after: int) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class LLMDisabledError(LynxError):
    """Raised before any network I/O when LLM calls are switched off or unconfigured."""

    exit_code = ExitCode.DISABLED
    code = "llm_disabled"
    http_status = 503


class LLMBudgetError(LynxError):
    code = "llm_budget"
    http_status = 413


class LLMCallError(LynxError):
    code = "llm_error"
    http_status = 502


class LLMQuotaError(LLMCallError):
    code = "llm_quota"
    http_status = 429


class LLMRateLimitError(LLMCallError):
    code = "llm_rate_limited"
    http_status = 429


class LLMTimeoutError(LLMCallError):
    code = "llm_timeout"
    http_status = 504


class LLMAuthError(LLMCallError):
    """The provider rejected the API key."""

    code = "llm_auth"
    http_status = 503
