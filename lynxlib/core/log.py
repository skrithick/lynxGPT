"""Structured JSON-lines logging on stderr with bound context."""

from __future__ import annotations

import json
import logging
import re
import sys
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from lynxlib.core.failures import Failure, classify

MAX_VALUE_CHARS = 300
MAX_TRACE_CHARS = 4_000
# The `user:password@` of a URL. A password may hold "/" or "@"; "host:8080/a@b" holds none.
_CREDENTIALS = re.compile(r"""(?<=://)(?:[^\s'"/:@]*:(?!\d+(?:[/'"\s]|$))\S*|[^\s'"/]*)@""")
_SECRET_KEYS = frozenset({"password", "secret", "api_key", "authorization", "token", "key"})
_ctx: ContextVar[dict[str, Any]] = ContextVar("lynx_log_ctx", default={})  # noqa: B039


def scrub(text: str) -> str:
    return _CREDENTIALS.sub("***@", text)


def _clean(key: str, value: Any) -> Any:
    if key in _SECRET_KEYS or key.endswith(("_password", "_secret", "_api_key")):
        return "***"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, dict):
        return {k: _clean(str(k), v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        items = [_clean(key, v) for v in value[:20]]
        return [*items, f"…(+{len(value) - 20})"] if len(value) > 20 else items
    text = scrub(str(value))  # before any cut, which could drop the "@" and keep the password
    if len(text) > MAX_VALUE_CHARS:
        return f"{text[:MAX_VALUE_CHARS]}…(+{len(text) - MAX_VALUE_CHARS})"
    return text


@contextmanager
def bind(**fields: Any) -> Iterator[None]:
    """Attach fields (run_id, site, session_id, step…) to every log line in this context."""
    token = _ctx.set({**_ctx.get(), **fields})
    try:
        yield
    finally:
        _ctx.reset(token)


class Logger:
    """`log.info("run.voided", "Run voided after retry failed", reason=...)`."""

    def __init__(self, component: str) -> None:
        self.component = component
        self._log = logging.getLogger(f"lynx.{component}")

    def _emit(
        self,
        level: int,
        event: str,
        message: str,
        fields: dict[str, Any],
        exc_info: BaseException | None = None,
    ) -> None:
        if self._log.isEnabledFor(level):
            extra = {"lynx": (self.component, event, {**_ctx.get(), **fields})}
            self._log.log(level, message, extra=extra, stacklevel=3, exc_info=exc_info)

    def debug(self, event: str, message: str, **fields: Any) -> None:
        self._emit(logging.DEBUG, event, message, fields)

    def info(self, event: str, message: str, **fields: Any) -> None:
        self._emit(logging.INFO, event, message, fields)

    def warning(self, event: str, message: str, **fields: Any) -> None:
        self._emit(logging.WARNING, event, message, fields)

    def error(
        self, event: str, message: str, *, exc_info: BaseException | None = None, **fields: Any
    ) -> None:
        self._emit(logging.ERROR, event, message, fields, exc_info)

    def failure(
        self,
        event: str,
        message: str,
        exc: BaseException | None = None,
        *,
        service: str | None = None,
        kind: Failure | None = None,
        recovered: bool = False,
        **fields: Any,
    ) -> Failure:
        """Log a failure with its kind as `error_type`, and return the kind.

        The kind comes from `classify(exc, service)` unless `kind` is given, as for a failure
        without an exception. `recovered` (a retry or a fallback took over) logs a warning.
        """
        found = kind or classify(exc, service)
        if exc is not None:
            fields["error"] = repr(exc)
        level = logging.WARNING if recovered else logging.ERROR
        where = {"service": service} if service else {}
        self._emit(level, event, message, {"error_type": found.value, **where, **fields})
        return found


def cleaned(fields: dict[str, Any]) -> dict[str, Any]:
    """`fields` as a log line shows them: secrets masked, logins in URLs hidden, long text cut."""
    return {k: _clean(k, v) for k, v in fields.items()}


def get_logger(component: str) -> Logger:
    return Logger(component)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        component, event, fields = getattr(record, "lynx", (record.name, "thirdparty.log", {}))
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "component": component,
            "event": event,
            "msg": _clean("msg", record.getMessage()),
        }
        for k, v in fields.items():
            payload.setdefault(k, _clean(k, v))
        if record.exc_info and record.exc_info[1] is not None:
            payload["exc"] = _clean("exc", repr(record.exc_info[1]))
            trace = scrub("".join(traceback.format_exception(record.exc_info[1])))
            if len(trace) > MAX_TRACE_CHARS:  # the end says what went wrong and where
                trace = f"…{trace[-MAX_TRACE_CHARS:]}"
            payload["trace"] = trace
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(level: str = "INFO") -> None:
    """Install the JSON handler on stderr; quiet noisy third-party loggers."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.WARNING)
    logging.getLogger("lynx").setLevel(level.upper())
    for noisy in ("httpx", "httpcore", "openai"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):  # JSON lines for the server too
        lg = logging.getLogger(name)
        lg.handlers.clear()
        lg.propagate = True
