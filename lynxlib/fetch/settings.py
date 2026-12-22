"""Fetch settings."""

from __future__ import annotations

from pydantic import Field

from lynxlib.core.config import BaseConfig


class FetchSettings(BaseConfig):
    fetch_delay_s: float = Field(1.0, ge=0)  # least time between two request starts to a host
    fetch_per_host: int = Field(1, ge=1)  # requests in flight to one host
    fetch_retries: int = Field(3, ge=0)
    fetch_timeout_s: float = Field(30.0, gt=0)
    fetch_verify_tls: bool = True
    fetch_user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
