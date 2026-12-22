"""Web server settings."""

from __future__ import annotations

from pydantic import Field, SecretStr

from lynxlib.core.config import BaseConfig, CsvList


class WebSettings(BaseConfig):
    cors_origins: CsvList = Field(default_factory=lambda: ["http://localhost:5173"])
    gzip_min_bytes: int = 1_024
    # Only behind a proxy that appends X-Forwarded-For; otherwise clients set the header
    # themselves and dodge the per-IP limits.
    trust_proxy_headers: bool = False
    admin_token: SecretStr = SecretStr("")  # empty: the admin routes are off
