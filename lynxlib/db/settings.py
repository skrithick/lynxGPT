"""Database settings, and the URL rewrites that make a pasted URL work."""

from __future__ import annotations

from pydantic import Field, field_validator
from sqlalchemy import URL, make_url

from lynxlib.core.config import BaseConfig
from lynxlib.core.errors import ConfigError

SUPABASE_HOSTS = (".supabase.com", ".supabase.co")
SUPABASE_TRANSACTION_POOLER_PORT = 6543
URL_NOT_SET = "DATABASE_URL is not set (add it to .env)"
_POSTGRES_SCHEMES = ("postgres", "postgresql", "postgresql+asyncpg")
_TLS_MODES = ("require", "verify-ca", "verify-full")


def _parse(url: str) -> URL:
    try:
        return make_url(url)
    except Exception:
        # The parser's own message can quote part of the password.
        raise ValueError("DATABASE_URL is not a readable Postgres URL") from None


def normalize_url(url: str) -> str:
    """Accept a Postgres URL as dashboards show it; Supabase: always TLS, never transaction mode."""
    scheme, separator, rest = url.partition("://")
    if not separator or scheme not in _POSTGRES_SCHEMES:
        return url
    # Edited as text, so the password and a `?host=/socket/path` stay exactly as written.
    credentials, at, location = rest.rpartition("@")
    location, _, query = location.partition("?")
    params = [
        f"ssl={p.removeprefix('sslmode=')}" if p.startswith("sslmode=") else p
        for p in query.split("&")
        if p
    ]
    base = f"postgresql+asyncpg://{credentials}{at}{location}"
    parsed = _parse(base)
    if (parsed.host or "").lower().endswith(SUPABASE_HOSTS):
        if parsed.port == SUPABASE_TRANSACTION_POOLER_PORT:
            raise ValueError(
                "Supabase port 6543 is the transaction pooler, which breaks the session advisory "
                "locks; use the session pooler on port 5432"
            )
        if not any(p.removeprefix("ssl=") in _TLS_MODES for p in params if p.startswith("ssl=")):
            params = [p for p in params if not p.startswith("ssl=")] + ["ssl=require"]
    return f"{base}?{'&'.join(params)}" if params else base


class DbSettings(BaseConfig):
    database_url: str = Field("", repr=False)  # holds the password
    db_pool_size: int = 5
    db_max_overflow: int = 5
    db_connect_timeout_s: float = 10.0  # asyncpg alone waits a minute for a silent server
    db_warm_connections: int = 4
    db_keep_warm_s: float = 25.0

    @field_validator("database_url")
    @classmethod
    def _normalize(cls, v: str) -> str:
        return normalize_url(v)

    def require_url(self, url: str | None = None) -> str:
        """The URL to connect to: `url` if given, else the configured one."""
        url = url or self.database_url
        if not url:
            raise ConfigError(URL_NOT_SET)
        return url
