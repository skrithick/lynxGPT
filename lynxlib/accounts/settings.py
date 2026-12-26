"""Account and session settings."""

from __future__ import annotations

from pydantic import Field

from lynxlib.core.config import BaseConfig, CsvList


class AccountSettings(BaseConfig):
    session_ttl_days: int = 30
    # Only emails at exactly these domains have an account; empty: any.
    auth_email_domains: CsvList = Field(default_factory=list)
    scrypt_n: int = 2**14  # password hashing cost, a power of two
    cache_auth_ttl_s: int = 300  # bearer token -> user; 0 = never cache
    # Rate limits: this many per window; 0 turns a limit off.
    rate_auth_per_ip: int = 30  # login and register attempts per client IP
    rate_auth_per_email: int = 10  # wrong passwords per account (stops guessing)
    rate_auth_window_s: int = 300
