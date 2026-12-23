"""Saved-search, digest and mail settings."""

from __future__ import annotations

from zoneinfo import ZoneInfo

from pydantic import Field, SecretStr, field_validator

from lynxlib.core.config import BaseConfig


class AlertSettings(BaseConfig):
    email_enabled: bool = False
    smtp_host: str = ""
    smtp_port: int = Field(587, ge=1, le=65535)
    smtp_user: str = ""
    smtp_password: SecretStr = SecretStr("")
    smtp_from: str = "lynx@localhost"
    smtp_starttls: bool = True
    app_base_url: str = "http://localhost:5173"  # where the links in a mail point
    digest_hour: int = Field(8, ge=0, le=23)  # local time in `digest_tz`
    digest_tz: str = "UTC"
    digest_poll_s: float = Field(60.0, gt=0)
    digest_max_records: int = Field(200, ge=1)  # listed in one mail; the rest are only counted
    saved_searches_max: int = Field(50, ge=1)  # per person

    @field_validator("smtp_from")
    @classmethod
    def _one_line(cls, v: str) -> str:
        if not v.isprintable():
            raise ValueError("must be one line of text")
        return v

    @field_validator("digest_tz")
    @classmethod
    def _known_zone(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (KeyError, ValueError, OSError):
            raise ValueError("unknown time zone; use a name such as UTC or Asia/Kolkata") from None
        return v
