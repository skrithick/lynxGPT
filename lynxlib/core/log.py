"""Structured JSON-lines logging on stderr with bound context."""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

MAX_VALUE_CHARS = 300
_SECRET_KEYS = frozenset({"password", "secret", "api_key", "authorization", "token", "key"})
_ctx: ContextVar[dict[str, Any]] = ContextVar("lynx_log_ctx", default={})  # noqa: B039


def _clean(key: str, value: Any) -> Any:
    if key in _SECRET_KEYS or key.endswith(("_password", "_secret", "_api_key")):
        return "***"
    if isinstance(value, str) and len(value) > MAX_VALUE_CHARS:
        return f"{value[:MAX_VALUE_CHARS]}…(+{len(value) - MAX_VALUE_CHARS})"
    if isinstance(value, (list, tuple)) and len(value) > 20:
        return [*value[:20], f"…(+{len(value) - 20})"]
    return value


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

    def _emit(self, level: int, event: str, message: str, fields: dict[str, Any]) -> None:
        if self._log.isEnabledFor(level):
            extra = {"lynx": (self.component, event, {**_ctx.get(), **fields})}
            self._log.log(level, message, extra=extra, stacklevel=3)

    def debug(self, event: str, message: str, **fields: Any) -> None:
        self._emit(logging.DEBUG, event, message, fields)

    def info(self, event: str, message: str, **fields: Any) -> None:
        self._emit(logging.INFO, event, message, fields)

    def warning(self, event: str, message: str, **fields: Any) -> None:
        self._emit(logging.WARNING, event, message, fields)

    def error(self, event: str, message: str, **fields: Any) -> None:
        self._emit(logging.ERROR, event, message, fields)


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
        return json.dumps(payload, default=str, ensure_ascii=False)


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
