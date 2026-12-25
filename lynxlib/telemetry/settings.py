"""Telemetry settings. The names are New Relic's own, which its agent reads too."""

from __future__ import annotations

from pydantic import Field

from lynxlib.core.config import BaseConfig


class TelemetrySettings(BaseConfig):
    new_relic_license_key: str = Field("", repr=False)  # empty: no telemetry
    new_relic_app_name: str = "lynx"  # one per process kind, such as "myapp-worker"
    telemetry_startup_s: float = Field(10.0, ge=0)  # the first event waits this long to connect
    telemetry_shutdown_s: float = Field(10.0, ge=0)  # closing waits this long to send the rest
