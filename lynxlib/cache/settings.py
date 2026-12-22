"""Cache settings."""

from __future__ import annotations

from pydantic import Field

from lynxlib.core.config import BaseConfig


class CacheSettings(BaseConfig):
    redis_url: str = Field("", repr=False)  # may hold a password
    redis_prefix: str = "lynx"  # apps sharing one Redis each take their own
    redis_timeout_s: float = 0.25  # a slow Redis must never slow a request down
    redis_retry_s: float = 30.0  # after an error, stay off Redis this long
    cache_local_max: int = 1000  # in-process entries kept
