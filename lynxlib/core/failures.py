"""A fixed list of failure kinds, and `classify`, which picks one for an exception.

A failure logged with `Logger.failure` carries one kind as `error_type`, so that monitoring can
count failures by kind. A kind that is missing is added here, never made up at the call site.
`classify` looks only at class names and status codes, so it imports no client library.
"""

from __future__ import annotations

from enum import StrEnum


class Failure(StrEnum):
    RATE_LIMITED = "rate_limited"  # told to slow down: HTTP 429, a provider's per-minute limit
    QUOTA_EXCEEDED = "quota_exceeded"  # a daily or billing quota is spent: 402, "per day"
    AUTH_FAILED = "auth_failed"  # a key is wrong or expired: 401 or 403 from an API
    TIMEOUT = "timeout"  # reached, but too slow
    NETWORK = "network"  # could not connect: DNS, refused, reset, proxy
    UPSTREAM_ERROR = "upstream_error"  # the other side broke: 5xx
    BLOCKED = "blocked"  # a site refused us: 401 or 403 from a site, bot protection
    NOT_FOUND = "not_found"  # the page is gone: 404
    SITE_CHANGED = "site_changed"  # the page loaded, but nothing was found where it used to be
    BAD_OUTPUT = "bad_output"  # a model or a parser returned something unusable
    DB_ERROR = "db_error"  # Postgres: a dropped connection, a failed statement
    CACHE_DOWN = "cache_down"  # Redis unreachable
    STORAGE_ERROR = "storage_error"  # the bucket
    UNKNOWN = "unknown"  # anything else, probably a bug


# Where a failure happened, which decides what some errors mean: a 403 from a model provider is a
# bad key, from a site it is a refusal.
SERVICES = ("site", "model", "db", "cache", "storage", "mail", "ocr", "api")

_TIMEOUT = {
    "TimeoutError",
    "Timeout",
    "ReadTimeout",
    "ConnectTimeout",
    "WriteTimeout",
    "PoolTimeout",
    "TimeoutException",
    "APITimeoutError",
}
_NETWORK = {
    "ConnectError",
    "ConnectionError",
    "APIConnectionError",
    "NetworkError",
    "RemoteProtocolError",
    "ConnectionResetError",
    "ConnectionRefusedError",
    "gaierror",
    "EndpointConnectionError",
    "ProxyError",
}
_DB = {
    "OperationalError",
    "InterfaceError",
    "DBAPIError",
    "PostgresError",
    "ConnectionDoesNotExistError",
    "PostgresConnectionError",
    "TooManyConnectionsError",
}
_STORAGE = {"ClientError", "NoCredentialsError", "BotoCoreError"}
# The library's own errors, by name, so that this module imports none of the blocks
_OWN = {
    "LLMAuthError": Failure.AUTH_FAILED,
    "LLMQuotaError": Failure.QUOTA_EXCEEDED,
    "LLMBudgetError": Failure.QUOTA_EXCEEDED,
    "LLMRateLimitError": Failure.RATE_LIMITED,
    "LLMTimeoutError": Failure.TIMEOUT,
    "TooManyRequests": Failure.RATE_LIMITED,
    "StorageError": Failure.STORAGE_ERROR,
}
_BAD_OUTPUT = {"JSONDecodeError", "ValidationError"}
_QUOTA_WORDS = ("per day", "daily", "billing", "insufficient", "credit", "budget")


def _rate_or_quota(text: str) -> Failure:
    return Failure.QUOTA_EXCEEDED if any(w in text for w in _QUOTA_WORDS) else Failure.RATE_LIMITED


def _status(exc: BaseException) -> int | None:
    for obj, name in (
        (exc, "status_code"),
        (exc, "status"),
        (getattr(exc, "response", None), "status_code"),
    ):
        code = getattr(obj, name, None)
        if isinstance(code, int):
            return code
    return None


def _from_status(code: int, service: str | None, text: str) -> Failure | None:
    if code == 429:
        return _rate_or_quota(text)
    if code == 402:
        return Failure.QUOTA_EXCEEDED
    if code in (401, 403):
        return Failure.BLOCKED if service == "site" else Failure.AUTH_FAILED
    if code == 404:
        return Failure.NOT_FOUND
    if code in (408, 504):
        return Failure.TIMEOUT
    if code >= 500:
        return Failure.UPSTREAM_ERROR
    return None


def classify(exc: BaseException | None, service: str | None = None) -> Failure:
    """The kind of `exc`; `service` is where it happened, one of `SERVICES`."""
    if exc is None:
        return Failure.UNKNOWN
    own = getattr(exc, "error_type", None)  # an exception may say what it is
    if isinstance(own, str) and own in Failure._value2member_map_:
        return Failure(own)
    mro = [c.__name__ for c in type(exc).__mro__]
    names = set(mro)
    text = str(exc).lower()
    for name in mro:  # the most specific of the library's own errors wins
        if name in _OWN:
            return _OWN[name]
    if "FetchError" in names:  # always a site; its status says the most, when it has one
        code = _status(exc)
        if code is not None:
            return _from_status(code, "site", text) or Failure.UNKNOWN
        if "BlockedError" in names:
            return Failure.BLOCKED
        return Failure.NETWORK if "UnreachableError" in names else Failure.UNKNOWN
    if names & {"AuthenticationError", "PermissionDeniedError"}:
        return Failure.AUTH_FAILED
    if "RateLimitError" in names:
        return _rate_or_quota(text)
    code = _status(exc)
    if code is not None and (found := _from_status(code, service, text)):
        return found
    if names & _TIMEOUT:
        found = Failure.TIMEOUT
    elif names & _DB:
        found = Failure.DB_ERROR
    elif names & _NETWORK:
        found = Failure.NETWORK
    elif names & _STORAGE:
        found = Failure.STORAGE_ERROR
    elif names & _BAD_OUTPUT:
        found = Failure.BAD_OUTPUT
    elif isinstance(exc, OSError):
        found = Failure.NETWORK
    else:
        found = Failure.UNKNOWN
    # A connection problem with the database, Redis or the bucket is a problem of that service.
    if found in (Failure.TIMEOUT, Failure.NETWORK, Failure.UNKNOWN):
        by_service = {
            "db": Failure.DB_ERROR,
            "cache": Failure.CACHE_DOWN,
            "storage": Failure.STORAGE_ERROR,
        }
        return by_service.get(service or "", found)
    return found
