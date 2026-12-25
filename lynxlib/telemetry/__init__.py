"""Events for a monitoring service (New Relic): failures by kind, model calls, what apps send."""

from lynxlib.telemetry.settings import TelemetrySettings
from lynxlib.telemetry.telemetry import (
    FAILURE_EVENT,
    MODEL_EVENT,
    FailureHandler,
    MemoryTelemetry,
    NewRelicTelemetry,
    NoTelemetry,
    Telemetry,
    TelemetryUsageSink,
    build_telemetry,
    unwatch_failures,
    watch_failures,
)

__all__ = [
    "FAILURE_EVENT",
    "MODEL_EVENT",
    "FailureHandler",
    "MemoryTelemetry",
    "NewRelicTelemetry",
    "NoTelemetry",
    "Telemetry",
    "TelemetrySettings",
    "TelemetryUsageSink",
    "build_telemetry",
    "unwatch_failures",
    "watch_failures",
]
