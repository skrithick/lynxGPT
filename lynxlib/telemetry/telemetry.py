"""Events for a monitoring service, and the failures and model calls sent as events.

`build_telemetry` gives `NoTelemetry` without a licence key, so nothing here is needed to run or to
test. Sending never raises: monitoring must not stop the work it watches.
"""

from __future__ import annotations

import logging
from types import ModuleType
from typing import TYPE_CHECKING, Any, Protocol

from lynxlib.core.log import cleaned, get_logger

if TYPE_CHECKING:
    from lynxlib.llm.types import UsageRecord, UsageSink
    from lynxlib.telemetry.settings import TelemetrySettings

log = get_logger("telemetry")

MAX_TEXT = 255  # longer text is cut; the full line stays in the log
FAILURE_EVENT = "AppError"
MODEL_EVENT = "LLMCall"


class Telemetry(Protocol):
    def event(self, name: str, **attrs: Any) -> None:
        """Send one event; plain values only, anything else is sent as text."""

    async def aclose(self) -> None:
        """Send what is left and stop."""


def _plain(attrs: dict[str, Any]) -> dict[str, str | int | float | bool]:
    out: dict[str, str | int | float | bool] = {}
    for key, value in cleaned(attrs).items():
        if value is None:
            continue
        if isinstance(value, (bool, int, float)):
            out[key] = value
        else:
            text = str(value)
            out[key] = text if len(text) <= MAX_TEXT else text[:MAX_TEXT]
    return out


class NoTelemetry:
    """What runs without a licence key: nothing is sent."""

    def event(self, name: str, **attrs: Any) -> None:
        return None

    async def aclose(self) -> None:
        return None


class MemoryTelemetry:
    """For tests: keeps each event as `(name, attrs)`, as they would be sent."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, str | int | float | bool]]] = []

    def event(self, name: str, **attrs: Any) -> None:
        self.events.append((name, _plain(attrs)))

    def named(self, name: str) -> list[dict[str, str | int | float | bool]]:
        return [attrs for n, attrs in self.events if n == name]

    async def aclose(self) -> None:
        return None


class NewRelicTelemetry:
    """Custom events through the New Relic Python agent (the `telemetry` extra).

    The agent connects at the first event, waiting up to `TELEMETRY_STARTUP_S`, so building this
    opens no connection. `agent` is the module `newrelic.agent`, or a stand-in in tests.
    """

    def __init__(self, settings: TelemetrySettings, agent: ModuleType | Any) -> None:
        self._settings = settings
        self._agent = agent
        self._app: Any = None
        self._failed = False

    def _application(self) -> Any:
        if self._app is None and not self._failed:
            try:
                self._agent.initialize()
                agent_settings = self._agent.global_settings()
                agent_settings.license_key = self._settings.new_relic_license_key
                agent_settings.app_name = self._settings.new_relic_app_name
                self._app = self._agent.register_application(
                    timeout=self._settings.telemetry_startup_s
                )
            except Exception as exc:
                self._failed = True  # one warning, then nothing more is tried
                log.warning("telemetry.unavailable", "Telemetry could not start", error=repr(exc))
        return self._app

    def event(self, name: str, **attrs: Any) -> None:
        app = self._application()
        if app is None:
            return
        try:
            self._agent.record_custom_event(name, _plain(attrs), application=app)
        except Exception as exc:
            log.debug("telemetry.event_lost", "An event could not be sent", error=repr(exc))

    async def aclose(self) -> None:
        if self._app is None:
            return
        try:
            self._agent.shutdown_agent(timeout=self._settings.telemetry_shutdown_s)
        except Exception as exc:
            log.warning("telemetry.close_failed", "Telemetry did not stop cleanly", error=repr(exc))


def build_telemetry(settings: TelemetrySettings) -> Telemetry:
    """New Relic when a licence key is set and the agent is installed, else `NoTelemetry`."""
    if not settings.new_relic_license_key:
        return NoTelemetry()
    try:
        from newrelic import agent
    except ImportError:
        log.warning(
            "telemetry.not_installed",
            "NEW_RELIC_LICENSE_KEY is set but the agent is missing: uv sync --extra telemetry",
        )
        return NoTelemetry()
    return NewRelicTelemetry(settings, agent)


class FailureHandler(logging.Handler):
    """Sends every logged failure as an `AppError` event.

    Errors always, warnings only when they carry an `error_type` (from `Logger.failure`). An error
    without one counts as `unknown`. Fields are masked as in the log; the full error text stays
    in the log only.
    """

    def __init__(self, telemetry: Telemetry) -> None:
        super().__init__(logging.WARNING)
        self._telemetry = telemetry

    def emit(self, record: logging.LogRecord) -> None:
        default: tuple[str, str, dict[str, Any]] = (record.name, "thirdparty.log", {})
        component, event, fields = getattr(record, "lynx", default)
        kind = fields.get("error_type")
        if kind is None and record.levelno < logging.ERROR:
            return
        attrs = {k: v for k, v in fields.items() if k not in ("error", "error_type")}
        self._telemetry.event(
            FAILURE_EVENT,
            **attrs,
            component=component,
            event=event,
            error_type=kind or "unknown",
            level=record.levelname.lower(),
        )


def watch_failures(telemetry: Telemetry) -> FailureHandler:
    """Install a `FailureHandler` on the library's and apps' loggers; remove it when done."""
    handler = FailureHandler(telemetry)
    logging.getLogger("lynx").addHandler(handler)
    return handler


def unwatch_failures(handler: FailureHandler) -> None:
    logging.getLogger("lynx").removeHandler(handler)


class TelemetryUsageSink:
    """Passes each model call on to `inner`, and sends it as an `LLMCall` event."""

    def __init__(self, inner: UsageSink, telemetry: Telemetry) -> None:
        self._inner = inner
        self._telemetry = telemetry

    async def record(self, rec: UsageRecord) -> None:
        await self._inner.record(rec)
        self._telemetry.event(
            MODEL_EVENT,
            purpose=rec.purpose.value,
            model=rec.model,
            input_tokens=rec.input_tokens,
            output_tokens=rec.output_tokens,
            ok=rec.ok,
        )
