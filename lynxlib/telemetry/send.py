"""Sending the log to Logfire: every line of the library and the apps, but only safe fields.

Nothing is captured by itself. Numbers go as they are; a text only if its name is in `_TEXTS`, and
an error only as its class and kind. So a new field stays in the log until somebody lists it here.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from typing import Any
from urllib.parse import urlsplit

from lynxlib.core.log import get_logger, scrub
from lynxlib.telemetry.settings import TelemetrySettings

log = get_logger("telemetry")

MAX_TEXT = 200
CLOSE_WAIT_MS = 5_000
# Words that the code chooses, not a person. Never a question, a search, a name or an email.
_TEXTS = frozenset(
    {
        "app", "board", "call", "cause", "code", "command", "corpus", "db", "gauge", "held", "kind",
        "method", "mode", "model", "op", "outcome", "part", "platform", "purpose", "request_id",
        "result", "route", "run", "run_id", "site", "skipped", "slug", "source", "state", "status",
        "step", "stopped_by", "table", "tool", "until", "verdict",
    }
)  # fmt: skip
_ADDRESSES = frozenset({"item", "path", "url"})  # sent without what follows "?"
_CODE = re.compile(r"[\w.:-]{1,60}")  # a reason in one word is a code; in more, it may quote
_CLASS = re.compile(r"[A-Za-z_][\w.]*")  # of `TimeoutError('…')` or `TimeoutError: …`
_RAISED = re.compile(r"\b(\w+(?:Error|Exception|Warning)): [^;]*")  # another library's own words
_QUERY = re.compile(r"(https?://[^\s?#]+)[?#]\S*")
_OWN = ("logfire", "opentelemetry", "urllib3", "requests")  # sending these could go round for ever
_LEVELS = {"WARNING": "warn", "CRITICAL": "fatal"}
# The first that the name of the error holds, in lower case.
_KINDS = (
    ("timeout", "timeout"), ("ratelimit", "rate_limited"), ("rate_limit", "rate_limited"),
    ("toomany", "rate_limited"), ("quota", "quota"), ("budget", "quota"), ("auth", "key"),
    ("permission", "key"), ("blocked", "blocked"), ("storage", "storage"), ("llm", "model"),
    ("dbapi", "database"), ("operationalerror", "database"), ("interfaceerror", "database"),
    ("postgres", "database"), ("sqlalchemy", "database"), ("unavailable", "database"),
    ("gaierror", "network"), ("connect", "network"), ("network", "network"), ("fetch", "network"),
    ("oserror", "network"),
)  # fmt: skip


def error_kind(name: str) -> str:
    """What kind of failure an error's class, or a code, stands for; "other" if it is not known."""
    low = name.lower()
    return next((kind for part, kind in _KINDS if part in low), "other")


def _text(value: str) -> str:
    return scrub(value)[:MAX_TEXT]


def _address(value: str) -> str:
    """An address or a path without the user, the query and the fragment."""
    try:
        parts = urlsplit(value)
        host = parts.hostname
    except ValueError:
        return ""
    return _text(f"{parts.scheme}://{host}{parts.path}" if host else parts.path)


def safe_fields(fields: dict[str, Any]) -> dict[str, Any]:
    """What of a log line's fields may leave the machine."""
    out: dict[str, Any] = {}
    for key, value in fields.items():
        if isinstance(value, (bool, int, float)):
            if not key.endswith("_id"):  # a person's or a row's
                out[key] = value
        elif not isinstance(value, str):
            continue
        elif key in _TEXTS:
            out[key] = _text(value)
        elif key in _ADDRESSES:
            out[key] = _address(value)
        elif key == "reason" and _CODE.fullmatch(value):
            out[key] = value
        elif key == "problem":  # `report_source`: why a public site could not be read
            out[key] = _text(_QUERY.sub(r"\1", _RAISED.sub(r"\1", value)))
        elif key == "error" and (name := _CLASS.match(value)):
            out["error"] = name[0].rstrip(".")
    return out


class _Handler(logging.Handler):
    def __init__(self, logfire: Any) -> None:
        super().__init__(logging.INFO)
        self._logfire = logfire

    def emit(self, record: logging.LogRecord) -> None:
        with contextlib.suppress(Exception):  # monitoring must not stop the work it watches
            self._send(record)

    def _send(self, record: logging.LogRecord) -> None:
        own = getattr(record, "lynx", None)
        if own is None:  # another library's: its text could hold anything
            if record.levelno < logging.WARNING or record.name.startswith(_OWN):
                return
            component, event, fields = record.name, "thirdparty.log", {}
            message = "A library reported a problem"
        else:
            component, event, fields = own
            message = record.getMessage().partition(": ")[
                0
            ]  # some end with a reason, which may quote
        safe = safe_fields(fields)
        if record.exc_info and record.exc_info[0] is not None:
            safe["error"] = record.exc_info[0].__name__
        if record.levelno >= logging.WARNING:
            named = str(safe.get("kind") or safe.get("code") or safe.get("error") or "")
            safe["error_kind"] = error_kind(named)
        self._logfire.log(
            _LEVELS.get(record.levelname, record.levelname.lower()),
            message.replace("{", "{{").replace("}", "}}"),
            {
                "component": component,
                "event": event,
                "app": component.partition(".")[0],  # unless a run or a request says it
                **safe,
                "code.filepath": "",  # else Logfire adds ours, whose folders can name a person
            },
            _span_name=event,
        )


class Telemetry:
    """The sending, for as long as the process runs. `aclose` sends what is left."""

    def __init__(self, logfire: Any) -> None:
        self._logfire = logfire
        self._handler = _Handler(logfire)
        logging.getLogger().addHandler(self._handler)

    async def aclose(self) -> None:
        logging.getLogger().removeHandler(self._handler)
        await asyncio.to_thread(self._logfire.shutdown, timeout_millis=CLOSE_WAIT_MS)


def start_telemetry(settings: TelemetrySettings, **options: Any) -> Telemetry | None:
    """Send the log from now on, in the background; None without a token or the package.

    Call it after `configure_logging`, which removes other handlers. `options` are for tests.
    """
    if not settings.logfire_token:
        return None
    try:
        import logfire
    except ImportError:
        log.warning("telemetry.missing", "LOGFIRE_TOKEN is set: uv sync --extra monitoring")
        return None
    try:
        given: dict[str, Any] = {
            "local": True,
            "send_to_logfire": True,
            "token": settings.logfire_token,
            "service_name": settings.telemetry_service,
            "environment": settings.telemetry_environment or None,
            # Left out, the name of the computer is sent, which is often a person's.
            "resource_attributes": {"host.name": "hidden", "host.id": "hidden"},
            "console": False,
            "metrics": False,
            "inspect_arguments": False,
            "distributed_tracing": False,
            "scrubbing": False,  # `safe_fields` is stricter, and this would hide /auth/ routes
        }
        return Telemetry(logfire.configure(**(given | options)))
    except Exception as exc:
        log.warning("telemetry.failed", "Monitoring did not start", error=type(exc).__name__)
        return None
