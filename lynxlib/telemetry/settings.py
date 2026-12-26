"""Telemetry settings."""

from __future__ import annotations

from pydantic import Field

from lynxlib.core.config import BaseConfig


class TelemetrySettings(BaseConfig):
    logfire_token: str = Field("", repr=False)  # a write token of Logfire; empty: nothing is sent
    telemetry_service: str = "lynx"  # one per kind of process, such as "lynx-server"
    telemetry_environment: str = ""  # such as "production" or "local"
    telemetry_every_s: float = Field(300.0, ge=0)  # how often sizes and health are read; 0: never
