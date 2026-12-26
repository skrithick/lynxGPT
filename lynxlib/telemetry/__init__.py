"""What a process does, reported the same way by every app, and sent to a monitoring service.

Apps call `tracked`, `track_run`, `report_source` and `measure`. These only log, so they work
without any service; with a token, `start_telemetry` sends every log line on, without what is
private.
"""

from lynxlib.telemetry.report import Gauge, Run, measure, report_source, track_run, tracked
from lynxlib.telemetry.send import Telemetry, start_telemetry
from lynxlib.telemetry.settings import TelemetrySettings

__all__ = [
    "Gauge",
    "Run",
    "Telemetry",
    "TelemetrySettings",
    "measure",
    "report_source",
    "start_telemetry",
    "track_run",
    "tracked",
]
