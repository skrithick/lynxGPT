"""Accounts, and opaque bearer tokens of which only the sha256 is stored.

With Redis configured, a token's user is cached for `cache_auth_ttl_s` (never past the session's
expiry) so most requests skip the sessions query. Every change that ends a session or alters what
is cached (logout, password change, profile, admin rights, deletion) drops the cached entries.
Entries are kept in Redis only, never in this process, where another process could not drop them.
If Redis cannot be reached while an entry is being dropped, it lives until its TTL ends.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Row, delete, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from lynxlib.accounts.models import User, UserSession
from lynxlib.accounts.passwords import (
    check_password,
    dummy_hash,
    hash_password,
    storable,
    verify_password,
)
from lynxlib.accounts.settings import AccountSettings
from lynxlib.cache import Cache
from lynxlib.core.clock import Clock
from lynxlib.core.errors import Conflict, TooManyRequests, Unauthorized, ValidationFailed
from lynxlib.db import Database

MAX_PROFILE_BYTES = 16_384
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_BAD_LOGIN = "invalid email or password"


@dataclass(frozen=True, slots=True)
class AuthUser:
    id: int
    email: str
    profile: dict[str, Any] = field(default_factory=dict)
    is_admin: bool = False


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def normalize_email(email: str) -> str:
    e = email.strip().lower()
    if len(e) > 254 or not _EMAIL.match(e) or not storable(e):
        raise ValidationFailed("enter a valid email address")
    return e


def _email_key(email: str) -> str:
    """Rate-limit keys never hold raw emails."""
    normal = email.strip().lower().encode("utf-8", "surrogatepass")
    return hashlib.sha256(normal).hexdigest()[:20]


def _storable_json(value: object) -> bool:
    """Whether Postgres can hold the value as JSON."""
    if isinstance(value, str):
        return storable(value)
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        return all(_storable_json(k) and _storable_json(v) for k, v in value.items())
    if isinstance(value, list | tuple):
        return all(_storable_json(v) for v in value)
    return True


async def _verify(password: str, stored: str) -> bool:
    return await asyncio.to_thread(verify_password, password, stored)


class Accounts:
    def __init__(self, db: Database, cache: Cache, clock: Clock, settings: AccountSettings) -> None:
        self._db = db
        self._cache = cache
        self._clock = clock
        self._settings = settings
        self._domains = [d.lower().removeprefix("@") for d in settings.auth_email_domains]

    # --- signing in and out -----------------------------------------------------------------

    async def register(self, email: str, password: str) -> tuple[str, AuthUser]:
        e = normalize_email(email)
        self._require_domain(e)
        check_password(password)
        pw = await self._hash(password)
        async with self._db.session() as s, s.begin():
            uid = await s.scalar(
                pg_insert(User)
                .values(email=e, password_hash=pw, created_at=self._clock.now())
                .on_conflict_do_nothing()
                .returning(User.id)
            )
            if uid is None:
                raise Conflict("an account with this email already exists")
            token = await self._new_session(s, uid)
        return token, AuthUser(uid, e, {})

    async def login(self, email: str, password: str) -> tuple[str, AuthUser]:
        """A new session for the right password; refused after too many wrong ones."""
        self._require_domain(email)
        row = await self._by_email(email)
        # An unknown email is checked too, so the time taken does not tell which emails exist.
        stored = (
            row.password_hash
            if row is not None
            else await asyncio.to_thread(dummy_hash, self._settings.scrypt_n)
        )
        if not await self._try_password(email, password, stored) or row is None:
            raise Unauthorized(_BAD_LOGIN)
        async with self._db.session() as s, s.begin():
            # A password change since the check above has already ended the account's sessions,
            # so none may be added for the old password. The lock holds off one starting now.
            current = await s.scalar(
                select(User.password_hash).where(User.id == row.id).with_for_update(read=True)
            )
            if current != stored:
                raise Unauthorized(_BAD_LOGIN)
            token = await self._new_session(s, row.id)
        return token, AuthUser(row.id, row.email, row.profile, row.is_admin)

    async def logout(self, token: str) -> None:
        h = token_hash(token)
        async with self._db.session() as s, s.begin():
            await s.execute(delete(UserSession).where(UserSession.token_hash == h))
        await self._forget_tokens([h])

    async def authenticate(self, token: str) -> AuthUser | None:
        """Resolve a bearer token to its user: Redis first, else the database.

        Expired sessions never match, and a cached entry never outlives its session. Nor does one
        whose email is not allowed, or is no longer.
        """
        user = await self._session_user(token)
        return user if user is not None and self._allowed(user.email) else None

    async def _session_user(self, token: str) -> AuthUser | None:
        h = token_hash(token)
        now = self._clock.now()
        ttl_s = self._settings.cache_auth_ttl_s
        use_cache = self._cache.available and ttl_s > 0
        key = self._auth_key(h)
        if use_cache:
            hit = await self._cache.get_json(key)
            if hit is not None and datetime.fromisoformat(hit["expires_at"]) > now:
                await self._cache.count("cache_hit:auth")
                return AuthUser(hit["id"], hit["email"], hit["profile"], hit["is_admin"])
        row = await self._session_row(h, now)
        if row is not None and use_cache:
            await self._cache.count("cache_miss:auth")
            ttl = min(ttl_s, (row.expires_at - now).total_seconds())
            entry = {
                "id": row.id,
                "email": row.email,
                "profile": row.profile,
                "is_admin": row.is_admin,
                "expires_at": row.expires_at.isoformat(),
            }
            # A change made between the read and the write dropped the entry before it existed,
            # and would be hidden until the TTL ends. Reading again catches it: a later change
            # drops the entry that is there now. An entry that could not be checked goes too.
            try:
                await self._cache.set_json(key, entry, ttl)
                latest = await self._session_row(h, now)
            except BaseException:  # cancellation included
                await self._cache.delete(key)
                raise
            if latest != row:
                await self._cache.delete(key)
                row = latest
        if row is None:
            return None
        return AuthUser(row.id, row.email, row.profile, row.is_admin)

    # --- the account ------------------------------------------------------------------------

    async def update_profile(self, user_id: int, profile: Any) -> dict[str, Any]:
        if not isinstance(profile, dict):
            raise ValidationFailed("profile must be a JSON object")
        if not _storable_json(profile):
            raise ValidationFailed("profile holds a value that cannot be stored")
        if len(json.dumps(profile)) > MAX_PROFILE_BYTES:
            raise ValidationFailed("profile is too large")
        async with self._db.session() as s, s.begin():
            await s.execute(update(User).where(User.id == user_id).values(profile=profile))
        await self._forget_user(user_id)
        return profile

    async def change_password(self, user_id: int, current: str, new: str, keep_token: str) -> None:
        """Set a new password and revoke every session except the caller's."""
        await self._require_password(user_id, current, "current password is incorrect")
        check_password(new)
        pw = await self._hash(new)
        async with self._db.session() as s, s.begin():
            await s.execute(update(User).where(User.id == user_id).values(password_hash=pw))
            ended = await s.scalars(
                delete(UserSession)
                .where(
                    UserSession.user_id == user_id,
                    UserSession.token_hash != token_hash(keep_token),
                )
                .returning(UserSession.token_hash)
            )
            hashes = list(ended)
        await self._forget_tokens(hashes)

    async def delete_account(self, user_id: int, password: str) -> None:
        await self._require_password(user_id, password, "password is incorrect")
        async with self._db.session() as s, s.begin():
            # Holds off a login until the account is gone, so that none can add a session
            # that is missing from the list below and so stays cached.
            await s.execute(select(User.id).where(User.id == user_id).with_for_update())
            ended = await s.scalars(
                select(UserSession.token_hash).where(UserSession.user_id == user_id)
            )
            hashes = list(ended)
            await s.execute(delete(User).where(User.id == user_id))  # sessions cascade
        await self._forget_tokens(hashes)

    async def end_sessions(self, user_id: int) -> int:
        """Sign a user out everywhere. Returns how many sessions were ended."""
        async with self._db.session() as s, s.begin():
            ended = await s.scalars(
                delete(UserSession)
                .where(UserSession.user_id == user_id)
                .returning(UserSession.token_hash)
            )
            hashes = list(ended)
        await self._forget_tokens(hashes)
        return len(hashes)

    async def set_admin(self, user_id: int, value: bool) -> None:
        async with self._db.session() as s, s.begin():
            await s.execute(update(User).where(User.id == user_id).values(is_admin=value))
        await self._forget_user(user_id)

    async def id_by_email(self, email: str) -> int | None:
        row = await self._by_email(email)
        return None if row is None else row.id

    # --- plumbing ---------------------------------------------------------------------------

    def _allowed(self, email: str) -> bool:
        return not self._domains or email.strip().lower().rpartition("@")[2] in self._domains

    def _require_domain(self, email: str) -> None:
        if not self._allowed(email):
            raise ValidationFailed(f"use your {' or '.join(f'@{d}' for d in self._domains)} email")

    async def _by_email(self, email: str) -> Row[Any] | None:
        e = email.strip().lower()
        if not storable(e):  # no account can have it, and the database would not take it
            return None
        async with self._db.read() as s:
            return (
                await s.execute(
                    select(
                        User.id, User.email, User.password_hash, User.profile, User.is_admin
                    ).where(func.lower(User.email) == e)
                )
            ).first()

    async def _session_row(self, h: str, now: datetime) -> Row[Any] | None:
        async with self._db.read() as s:
            return (
                await s.execute(
                    select(User.id, User.email, User.profile, User.is_admin, UserSession.expires_at)
                    .join(UserSession, UserSession.user_id == User.id)
                    .where(UserSession.token_hash == h, UserSession.expires_at > now)
                )
            ).first()

    async def _hash(self, password: str) -> str:
        return await asyncio.to_thread(hash_password, password, self._settings.scrypt_n)

    async def _try_password(self, email: str, password: str, stored: str) -> bool:
        """Whether the password matches; refused after too many wrong ones for the account.

        The limit is here, not in a route guard, so that no app can leave it out. It stops
        password guessing spread over many IPs. Only wrong passwords count, so the owner can
        still get in while someone else guesses, until the failures reach the limit.
        """
        limit, window = self._settings.rate_auth_per_email, self._settings.rate_auth_window_s
        who = _email_key(email)
        if limit > 0:
            failed, retry_after = await self._cache.used("login_fail", who, window)
            if failed >= limit:
                await self._cache.count("rate_limited:login_fail")
                raise TooManyRequests(
                    "Too many wrong passwords for this account. "
                    f"Try again in {retry_after} seconds.",
                    retry_after=retry_after,
                )
        if await _verify(password, stored):
            return True
        await self._cache.hit("login_fail", who, limit, window)
        return False

    async def _require_password(self, user_id: int, password: str, refusal: str) -> None:
        """For a signed-in user confirming a change with their current password."""
        async with self._db.read() as s:
            row = (
                await s.execute(select(User.email, User.password_hash).where(User.id == user_id))
            ).first()
        if row is None or not await self._try_password(row.email, password, row.password_hash):
            raise Unauthorized(refusal)

    async def _new_session(self, s: AsyncSession, user_id: int) -> str:
        token = secrets.token_urlsafe(32)
        now = self._clock.now()
        await s.execute(
            insert(UserSession).values(
                token_hash=token_hash(token),
                user_id=user_id,
                created_at=now,
                expires_at=now + timedelta(days=self._settings.session_ttl_days),
            )
        )
        return token

    def _auth_key(self, h: str) -> str:
        return self._cache.key("auth", h)

    async def _forget_tokens(self, hashes: list[str]) -> None:
        """Drop cached sessions so the next request re-reads the database."""
        await self._cache.delete(*(self._auth_key(h) for h in hashes))

    async def _forget_user(self, user_id: int) -> None:
        """Drop every cached session of a user (profile or admin rights changed)."""
        if not self._cache.configured:
            return
        async with self._db.read() as s:
            hashes = list(
                await s.scalars(
                    select(UserSession.token_hash).where(UserSession.user_id == user_id)
                )
            )
        await self._forget_tokens(hashes)
