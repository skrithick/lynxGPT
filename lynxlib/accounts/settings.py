"""Account and session settings."""

from __future__ import annotations

from lynxlib.core.config import BaseConfig


class AccountSettings(BaseConfig):
    session_ttl_days: int = 30
    scrypt_n: int = 2**14  # password hashing cost, a power of two
    cache_auth_ttl_s: int = 300  # bearer token -> user; 0 = never cache
    # Rate limits: this many per window; 0 turns a limit off.
    rate_auth_per_ip: int = 30  # login and register attempts per client IP
    rate_auth_per_email: int = 10  # failed logins per account (stops password guessing)
    rate_auth_window_s: int = 300
