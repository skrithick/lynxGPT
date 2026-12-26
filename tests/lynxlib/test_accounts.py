"""Accounts, bearer-token sessions, the session cache and the guards built on them."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import httpx
import pytest
from fakeredis import aioredis
from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import Delete, delete, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from lynxlib.accounts import passwords
from lynxlib.accounts.guards import (
    AccountsDep,
    AdminUser,
    BearerToken,
    CurrentUser,
    limit_auth,
    per_user_limit,
)
from lynxlib.accounts.models import User, UserSession
from lynxlib.accounts.service import Accounts, AuthUser
from lynxlib.cache import Cache
from lynxlib.core.clock import FixedClock
from lynxlib.core.errors import Conflict, TooManyRequests, Unauthorized, ValidationFailed
from lynxlib.db import Database
from lynxlib.deps import Deps, Settings
from lynxlib.llm.fake import FakeLLM
from lynxlib.web.app import create_app

PW = "correct horse"
NEW_PW = "brand new password"
# So long that no test run straddles the end of a rate-limit window.
WINDOW = 10**9


def settings(**over: Any) -> Settings:
    values: dict[str, Any] = {"scrypt_n": 2**10, "rate_auth_window_s": WINDOW} | over
    return Settings(_env_file=None, **values)


def redis_cache() -> Cache:
    return Cache(aioredis.FakeRedis(decode_responses=True))


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock()


@pytest.fixture
def cache() -> Cache:
    return redis_cache()


@pytest.fixture
def accounts(db: Database, cache: Cache, clock: FixedClock) -> Accounts:
    return Accounts(db, cache, clock, settings())


async def count(db: Database, model: type[User] | type[UserSession]) -> int:
    async with db.read() as s:
        return await s.scalar(select(func.count()).select_from(model)) or 0


@pytest.fixture
def scrypt_calls(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The cost `n` of every scrypt run."""
    calls: list[int] = []
    real = passwords._scrypt

    def counting(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
        calls.append(n)
        return real(password, salt, n, r, p)

    monkeypatch.setattr(passwords, "_scrypt", counting)
    return calls


# --- passwords ------------------------------------------------------------------------------


def test_hash_format_and_verify() -> None:
    h = passwords.hash_password(PW, 2**10)
    scheme, n, r, p, salt, digest = h.split("$")
    assert (scheme, n, r, p) == ("scrypt", "1024", "8", "1")
    assert salt
    assert digest
    assert passwords.verify_password(PW, h)
    assert not passwords.verify_password("wrong", h)
    assert not passwords.verify_password(PW, "garbage")
    assert not passwords.verify_password("lone \ud800 surrogate", h)
    assert h != passwords.hash_password(PW, 2**10)


def test_setting_defaults() -> None:
    s = Settings(_env_file=None)
    assert s.session_ttl_days == 30
    assert s.scrypt_n == 2**14
    assert s.cache_auth_ttl_s == 300
    assert (s.rate_auth_per_ip, s.rate_auth_per_email, s.rate_auth_window_s) == (30, 10, 300)


# --- accounts -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("email", "password"),
    [
        ("nope", PW),
        ("a@b", PW),
        ("a\x00@example.com", PW),
        ("a\ud800@example.com", PW),
        ("a@example.com", "short"),
        ("a@example.com", "x" * 257),
        ("a@example.com", "lone \ud800 surrogate"),
        ("a@example.com", "a nul \x00 inside"),
    ],
)
async def test_register_validation(accounts: Accounts, email: str, password: str) -> None:
    with pytest.raises(ValidationFailed):
        await accounts.register(email, password)


async def test_register_login_logout_authenticate(
    accounts: Accounts, db: Database, clock: FixedClock
) -> None:
    token, user = await accounts.register("  Me@Example.COM ", PW)
    assert user == AuthUser(user.id, "me@example.com", {}, False)

    async with db.read() as s:
        row = (await s.execute(select(UserSession.token_hash, UserSession.expires_at))).one()
    assert row.token_hash != token
    assert len(row.token_hash) == 64
    assert (row.expires_at - clock.now()).days == 30

    assert await accounts.authenticate(token) == user
    assert await accounts.authenticate("bogus") is None

    token2, again = await accounts.login("ME@example.com", PW)
    assert again == user
    assert token2 != token
    for email, password in [("me@example.com", "wrong password"), ("who@example.com", PW)]:
        with pytest.raises(Unauthorized):
            await accounts.login(email, password)

    await accounts.logout(token2)
    assert await accounts.authenticate(token2) is None
    assert await accounts.authenticate(token) is not None

    clock.advance(days=31)
    assert await accounts.authenticate(token) is None  # although it was cached


async def test_email_case_and_spaces_do_not_make_a_second_account(
    accounts: Accounts, db: Database
) -> None:
    _, user = await accounts.register("Me@Example.com", PW)
    for spelling in ["me@example.com", "  ME@EXAMPLE.COM  ", "me@Example.com\n"]:
        with pytest.raises(Conflict):
            await accounts.register(spelling, PW)
        assert await accounts.id_by_email(spelling) == user.id
    assert await count(db, User) == 1
    assert await accounts.id_by_email("who@example.com") is None
    assert await accounts.id_by_email("who\x00@example.com") is None


async def test_profile_password_and_delete(accounts: Accounts, db: Database) -> None:
    t1, user = await accounts.register("p@example.com", PW)
    t2, _ = await accounts.login("p@example.com", PW)
    assert await accounts.update_profile(user.id, {"skills": ["python"]}) == {"skills": ["python"]}
    me = await accounts.authenticate(t1)
    assert me is not None
    assert me.profile == {"skills": ["python"]}

    with pytest.raises(Unauthorized):
        await accounts.change_password(user.id, "wrong", NEW_PW, t1)
    with pytest.raises(ValidationFailed):
        await accounts.change_password(user.id, PW, "short", t1)
    await accounts.change_password(user.id, PW, NEW_PW, t1)
    assert await accounts.authenticate(t1) is not None
    assert await accounts.authenticate(t2) is None
    await accounts.login("p@example.com", NEW_PW)

    with pytest.raises(Unauthorized):
        await accounts.delete_account(user.id, PW)
    await accounts.delete_account(user.id, NEW_PW)
    assert await count(db, User) == 0
    assert await count(db, UserSession) == 0
    assert await accounts.authenticate(t1) is None


@pytest.mark.parametrize(
    "profile",
    [
        ["not", "an", "object"],
        {"big": "x" * 20_000},
        {"name": "a\x00b"},
        {"a\ud800": 1},
        {"deep": [{"name": "\udfff"}]},
        {"n": float("nan")},
    ],
)
async def test_unusable_profiles_are_refused(accounts: Accounts, profile: Any) -> None:
    _, user = await accounts.register("p@example.com", PW)
    with pytest.raises(ValidationFailed):
        await accounts.update_profile(user.id, profile)


async def test_end_sessions_and_set_admin(accounts: Accounts) -> None:
    t1, user = await accounts.register("p@example.com", PW)
    t2, _ = await accounts.login("p@example.com", PW)
    assert await accounts.authenticate(t1) is not None  # cached
    await accounts.set_admin(user.id, True)
    me = await accounts.authenticate(t1)
    assert me is not None
    assert me.is_admin
    assert (await accounts.login("p@example.com", PW))[1].is_admin
    assert await accounts.end_sessions(user.id) == 3
    assert await accounts.authenticate(t1) is None
    assert await accounts.authenticate(t2) is None


# --- the session cache ----------------------------------------------------------------------


async def test_sessions_are_cached_in_redis_only(accounts: Accounts, cache: Cache) -> None:
    token, _ = await accounts.register("c@example.com", PW)
    for _ in range(3):
        assert await accounts.authenticate(token) is not None
    stats = await cache.counters()
    assert (stats["cache_miss:auth"], stats["cache_hit:auth"]) == (1, 2)
    assert not cache._local  # a copy here could not be dropped by another process


async def test_a_changed_password_ends_other_sessions_even_when_cached(
    accounts: Accounts,
) -> None:
    mine, user = await accounts.register("c@example.com", PW)
    theirs, _ = await accounts.login("c@example.com", PW)
    assert await accounts.authenticate(mine) is not None
    assert await accounts.authenticate(theirs) is not None
    await accounts.change_password(user.id, PW, NEW_PW, mine)
    assert await accounts.authenticate(theirs) is None
    assert await accounts.authenticate(mine) is not None


async def test_a_session_ended_while_being_cached_stays_ended(
    accounts: Accounts, cache: Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    token, _ = await accounts.register("c@example.com", PW)
    write = cache.set_json

    async def logout_first(*args: Any, **kwargs: Any) -> None:
        # After `authenticate` read the database, before it writes the cache.
        await accounts.logout(token)
        await write(*args, **kwargs)

    monkeypatch.setattr(cache, "set_json", logout_first)
    assert await accounts.authenticate(token) is None
    monkeypatch.setattr(cache, "set_json", write)
    assert await accounts.authenticate(token) is None


async def test_a_cached_session_does_not_outlive_the_session(
    accounts: Accounts, cache: Cache, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    token, _ = await accounts.register("c@example.com", PW)
    write = cache.set_json
    ttls: list[float] = []

    async def record(key: str, value: Any, ttl_s: float) -> None:
        ttls.append(ttl_s)
        await write(key, value, ttl_s)

    monkeypatch.setattr(cache, "set_json", record)
    clock.advance(days=30, seconds=-100)
    assert await accounts.authenticate(token) is not None
    assert ttls == [100]


@pytest.mark.parametrize("cancelled", [False, True])
async def test_an_unconfirmed_cache_entry_is_dropped(
    accounts: Accounts, cache: Cache, monkeypatch: pytest.MonkeyPatch, cancelled: bool
) -> None:
    token, _ = await accounts.register("c@example.com", PW)
    read = accounts._session_row
    reads: list[str] = []
    reading_again = asyncio.Event()

    async def fail_the_second(h: str, now: Any) -> Any:
        reads.append(h)
        if len(reads) == 1:
            return await read(h, now)
        reading_again.set()
        if cancelled:
            await asyncio.Event().wait()
        raise ConnectionResetError

    monkeypatch.setattr(accounts, "_session_row", fail_the_second)
    task = asyncio.create_task(accounts.authenticate(token))
    await reading_again.wait()
    if cancelled:
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancelled else ConnectionResetError):
        await task
    assert await cache.get_json(cache.key("auth", reads[0])) is None


async def test_a_login_during_deletion_leaves_no_cached_session(
    engine: AsyncEngine,
    db_url: str,
    cache: Cache,
    clock: FixedClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Needs two real connections, so what it writes is committed, and removed at the end.
    db = Database.from_settings(settings(), url=db_url)
    accounts = Accounts(db, cache, clock, settings())
    email = f"{uuid.uuid4().hex}@example.com"
    execute = AsyncSession.execute
    logins: list[asyncio.Task[str]] = []

    async def log_in() -> str:
        token, _ = await accounts.login(email, PW)
        assert await accounts.authenticate(token) is not None  # cached
        return token

    async def log_in_before_the_delete(
        self: AsyncSession, statement: Any, *args: Any, **kwargs: Any
    ) -> Any:
        if isinstance(statement, Delete) and not logins:
            logins.append(asyncio.create_task(log_in()))
            await asyncio.wait(logins, timeout=1)  # it has to wait for the deletion
        return await execute(self, statement, *args, **kwargs)

    try:
        _, user = await accounts.register(email, PW)
        monkeypatch.setattr(AsyncSession, "execute", log_in_before_the_delete)
        await accounts.delete_account(user.id, PW)
        try:
            token = await logins[0]
        except Unauthorized:
            return
        assert await accounts.authenticate(token) is None
    finally:
        monkeypatch.undo()
        async with db.session() as s, s.begin():
            await s.execute(delete(User).where(User.email == email))
        await db.dispose()


# --- logins ---------------------------------------------------------------------------------


async def test_unknown_email_costs_the_same_as_a_wrong_password(
    accounts: Accounts, scrypt_calls: list[int]
) -> None:
    await accounts.register("a@example.com", PW)
    passwords._dummy.cache_clear()
    scrypt_calls.clear()
    with pytest.raises(Unauthorized):
        await accounts.login("who@example.com", PW)
    assert scrypt_calls == [2**10, 2**10]  # the dummy hash, made once, then checked
    for email, password in [
        ("who@example.com", PW),
        ("a@example.com", "wrong password"),
        ("who\x00@example.com", PW),
    ]:
        scrypt_calls.clear()
        with pytest.raises(Unauthorized):
            await accounts.login(email, password)
        assert scrypt_calls == [2**10], email


@pytest.mark.parametrize("password", ["lone \ud800 surrogate", "a nul \x00 inside"])
async def test_odd_passwords_are_just_wrong(accounts: Accounts, password: str) -> None:
    token, user = await accounts.register("a@example.com", PW)
    with pytest.raises(Unauthorized):
        await accounts.login("a@example.com", password)
    with pytest.raises(Unauthorized):
        await accounts.change_password(user.id, password, NEW_PW, token)
    with pytest.raises(ValidationFailed):
        await accounts.change_password(user.id, PW, password, token)
    with pytest.raises(Unauthorized):
        await accounts.delete_account(user.id, password)


async def test_a_login_overtaken_by_a_password_change_gets_no_session(
    accounts: Accounts, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    token, user = await accounts.register("a@example.com", PW)
    verify = passwords.verify_password
    checked: list[bool] = []

    async def verify_then_change(password: str, stored: str) -> bool:
        ok = verify(password, stored)
        if not checked:
            checked.append(ok)
            await accounts.change_password(user.id, PW, NEW_PW, token)
        return ok

    monkeypatch.setattr("lynxlib.accounts.service._verify", verify_then_change)
    with pytest.raises(Unauthorized):
        await accounts.login("a@example.com", PW)
    assert await count(db, UserSession) == 1


async def fail_logins(accounts: Accounts, email: str, times: int) -> None:
    for _ in range(times):
        with pytest.raises(Unauthorized):
            await accounts.login(email, "wrong password")


@pytest.mark.parametrize("with_redis", [True, False])
async def test_only_failed_logins_count_against_an_account(
    db: Database, clock: FixedClock, with_redis: bool
) -> None:
    cache = redis_cache() if with_redis else Cache.disabled()
    accounts = Accounts(db, cache, clock, settings(rate_auth_per_email=3))
    await accounts.register("victim@x.com", PW)
    for _ in range(5):
        await accounts.login("victim@x.com", PW)
    await fail_logins(accounts, "victim@x.com", 3)
    for spelling in ["victim@x.com", "VICTIM@x.com "]:
        with pytest.raises(TooManyRequests) as refused:
            await accounts.login(spelling, PW)
        assert 1 <= refused.value.retry_after <= WINDOW
    assert (await cache.counters())["rate_limited:login_fail"] == 2
    await fail_logins(accounts, "other@x.com", 1)  # another account is not held back


async def test_wrong_current_passwords_count_against_the_account(
    db: Database, cache: Cache, clock: FixedClock
) -> None:
    accounts = Accounts(db, cache, clock, settings(rate_auth_per_email=3))
    token, user = await accounts.register("victim@x.com", PW)
    for _ in range(4):
        await accounts.change_password(user.id, PW, PW, token)  # right ones never count
    with pytest.raises(Unauthorized):
        await accounts.change_password(user.id, "wrong password", NEW_PW, token)
    with pytest.raises(Unauthorized):
        await accounts.delete_account(user.id, "wrong password")
    await fail_logins(accounts, "victim@x.com", 1)
    with pytest.raises(TooManyRequests):
        await accounts.change_password(user.id, PW, NEW_PW, token)
    with pytest.raises(TooManyRequests):
        await accounts.delete_account(user.id, PW)
    with pytest.raises(TooManyRequests):
        await accounts.login("victim@x.com", PW)
    assert await count(db, User) == 1


async def test_the_account_limit_can_be_turned_off(
    db: Database, cache: Cache, clock: FixedClock
) -> None:
    accounts = Accounts(db, cache, clock, settings(rate_auth_per_email=0))
    await fail_logins(accounts, "a@x.com", 12)


# --- over HTTP ------------------------------------------------------------------------------


class Credentials(BaseModel):
    email: str
    password: str


class ProfileBody(BaseModel):
    profile: dict[str, Any]


class PasswordBody(BaseModel):
    current_password: str
    new_password: str


class DeleteBody(BaseModel):
    password: str


routes = APIRouter()


def user_json(user: AuthUser) -> dict[str, Any]:
    return {
        "id": user.id,
        "email": user.email,
        "profile": user.profile,
        "is_admin": user.is_admin,
    }


@routes.post("/register", status_code=201, dependencies=[Depends(limit_auth)])
async def register_route(body: Credentials, accounts: AccountsDep) -> dict[str, Any]:
    token, user = await accounts.register(body.email, body.password)
    return {"token": token, "user": user_json(user)}


@routes.post("/login", dependencies=[Depends(limit_auth)])
async def login_route(body: Credentials, accounts: AccountsDep) -> dict[str, Any]:
    token, user = await accounts.login(body.email, body.password)
    return {"token": token, "user": user_json(user)}


@routes.post("/logout", status_code=204)
async def logout_route(accounts: AccountsDep, _: CurrentUser, token: BearerToken) -> None:
    await accounts.logout(token)


@routes.get("/me")
async def me_route(user: CurrentUser) -> dict[str, Any]:
    return user_json(user)


@routes.patch("/me")
async def patch_route(
    body: ProfileBody, accounts: AccountsDep, user: CurrentUser
) -> dict[str, Any]:
    return await accounts.update_profile(user.id, body.profile)


@routes.post("/password", status_code=204)
async def password_route(
    body: PasswordBody, accounts: AccountsDep, user: CurrentUser, token: BearerToken
) -> None:
    await accounts.change_password(user.id, body.current_password, body.new_password, token)


@routes.delete("/me", status_code=204)
async def delete_route(body: DeleteBody, accounts: AccountsDep, user: CurrentUser) -> None:
    await accounts.delete_account(user.id, body.password)


@routes.get("/admin")
async def admin_route(user: AdminUser) -> dict[str, str]:
    return {"email": user.email}


@routes.get("/limited", dependencies=[Depends(per_user_limit("probe", 2, WINDOW))])
async def limited_route() -> dict[str, bool]:
    return {"ok": True}


Client = httpx.AsyncClient
Register = Callable[..., Awaitable[dict[str, str]]]


@pytest.fixture
def deps(db: Database, cache: Cache, clock: FixedClock) -> Deps:
    return Deps(settings(), db, cache, FakeLLM(), clock)


@pytest.fixture
async def client(deps: Deps) -> AsyncIterator[Client]:
    app = create_app(deps, mounts=[("a", routes)])
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test/api/a/") as c:
        yield c


@pytest.fixture
def register(client: Client) -> Register:
    async def _register(email: str = "user@example.com") -> dict[str, str]:
        r = await client.post("register", json={"email": email, "password": PW})
        assert r.status_code == 201, r.text
        return {"Authorization": f"Bearer {r.json()['token']}"}

    return _register


async def test_register_login_me_logout(client: Client) -> None:
    r = await client.post("register", json={"email": "A@x.com", "password": PW})
    assert r.status_code == 201
    assert r.json()["user"] == {
        "id": r.json()["user"]["id"],
        "email": "a@x.com",
        "profile": {},
        "is_admin": False,
    }

    dup = await client.post("register", json={"email": "a@x.com", "password": PW})
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "conflict"

    bad = await client.post("login", json={"email": "a@x.com", "password": "nope nope"})
    assert bad.status_code == 401
    assert bad.json()["error"]["code"] == "unauthorized"

    login = await client.post("login", json={"email": "a@x.com", "password": PW})
    h = {"Authorization": f"Bearer {login.json()['token']}"}
    assert (await client.get("me", headers=h)).json()["email"] == "a@x.com"
    assert (await client.post("logout", headers=h)).status_code == 204
    assert (await client.get("me", headers=h)).status_code == 401


async def test_weak_password_and_bad_email(client: Client) -> None:
    r = await client.post("register", json={"email": "a@x.com", "password": "short"})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "weak_password"
    r = await client.post("register", json={"email": "nope", "password": PW})
    assert r.status_code == 422


@pytest.mark.parametrize("password", ["lone \ud800 surrogate", "a nul \x00 inside"])
async def test_odd_passwords_are_not_server_errors(
    client: Client, register: Register, password: str
) -> None:
    await register("a@x.com")
    json_type = {"Content-Type": "application/json"}
    for path, expected in [("register", 422), ("login", 401)]:
        email = "b@x.com" if path == "register" else "a@x.com"
        # Encoded here: httpx cannot encode a lone surrogate, but a client can send its escape.
        body = json.dumps({"email": email, "password": password})
        r = await client.post(path, content=body, headers=json_type)
        assert r.status_code == expected, r.text


@pytest.mark.parametrize(
    "authorization", [None, "Bearer nonsense", "Bearer ", "Basic abc", "nonsense"]
)
async def test_missing_or_unknown_token_is_401(client: Client, authorization: str | None) -> None:
    headers = {} if authorization is None else {"Authorization": authorization}
    r = await client.get("me", headers=headers)
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "unauthorized"


async def test_expired_session(client: Client, register: Register, clock: FixedClock) -> None:
    h = await register()
    assert (await client.get("me", headers=h)).status_code == 200
    clock.advance(days=30, seconds=1)
    assert (await client.get("me", headers=h)).status_code == 401


async def test_profile_update_is_not_served_stale(client: Client, register: Register) -> None:
    h = await register()
    await client.get("me", headers=h)
    r = await client.patch("me", json={"profile": {"titles": ["dev"]}}, headers=h)
    assert r.json() == {"titles": ["dev"]}
    assert (await client.get("me", headers=h)).json()["profile"] == {"titles": ["dev"]}
    bad = await client.patch("me", json={"profile": [1]}, headers=h)
    assert bad.status_code == 422


async def test_password_change_revokes_other_sessions(client: Client, register: Register) -> None:
    h1 = await register("p@x.com")
    login = await client.post("login", json={"email": "p@x.com", "password": PW})
    h2 = {"Authorization": f"Bearer {login.json()['token']}"}
    assert (await client.get("me", headers=h2)).status_code == 200  # now cached
    wrong = await client.post(
        "password", json={"current_password": "x" * 9, "new_password": NEW_PW}, headers=h1
    )
    assert wrong.status_code == 401
    ok = await client.post(
        "password", json={"current_password": PW, "new_password": NEW_PW}, headers=h1
    )
    assert ok.status_code == 204
    assert (await client.get("me", headers=h1)).status_code == 200
    assert (await client.get("me", headers=h2)).status_code == 401
    relog = await client.post("login", json={"email": "p@x.com", "password": NEW_PW})
    assert relog.status_code == 200


async def test_delete_account(client: Client, register: Register) -> None:
    h = await register()
    wrong = await client.request("DELETE", "me", json={"password": "wrong wrong"}, headers=h)
    assert wrong.status_code == 401
    ok = await client.request("DELETE", "me", json={"password": PW}, headers=h)
    assert ok.status_code == 204
    assert (await client.get("me", headers=h)).status_code == 401


async def test_admin_guard(client: Client, register: Register, accounts: Accounts) -> None:
    h = await register("boss@x.com")
    r = await client.get("admin", headers=h)  # also caches the session
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "forbidden"
    user_id = await accounts.id_by_email("boss@x.com")
    assert user_id is not None
    # `accounts` shares the app's database and cache, so the grant applies at once.
    await accounts.set_admin(user_id, True)
    assert (await client.get("admin", headers=h)).json() == {"email": "boss@x.com"}
    assert (await client.get("admin")).status_code == 401


async def test_auth_limited_per_ip(client: Client, deps: Deps) -> None:
    deps.settings = settings(rate_auth_per_ip=2, trust_proxy_headers=True)
    body = {"password": "wrong password"}
    for n in range(2):
        r = await client.post(
            "login",
            json={**body, "email": f"a{n}@x.com"},
            headers={"X-Forwarded-For": "1.2.3.4"},
        )
        assert r.status_code == 401
    r = await client.post(
        "register",
        json={**body, "email": "new@x.com"},
        headers={"X-Forwarded-For": "10.0.0.1, 1.2.3.4"},
    )
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "rate_limited"
    other = await client.post(
        "login", json={**body, "email": "z@x.com"}, headers={"X-Forwarded-For": "5.6.7.8"}
    )
    assert other.status_code == 401


async def test_account_limit_over_http(client: Client, register: Register, deps: Deps) -> None:
    deps.settings = settings(rate_auth_per_email=1)
    await register("v@x.com")
    bad = {"email": "v@x.com", "password": "wrong password"}
    assert (await client.post("login", json=bad)).status_code == 401
    r = await client.post("login", json=bad)
    assert r.status_code == 429
    assert 1 <= int(r.headers["retry-after"]) <= WINDOW


async def test_per_user_limit(client: Client, register: Register) -> None:
    first, second = await register("one@x.com"), await register("two@x.com")
    codes = [(await client.get("limited", headers=first)).status_code for _ in range(3)]
    assert codes == [200, 200, 429]
    assert (await client.get("limited", headers=second)).status_code == 200
    assert (await client.get("limited")).status_code == 401


@pytest.mark.parametrize("domains", [["x.com", "y.org"], ["@X.com", "Y.org"]])
async def test_only_emails_of_the_allowed_domains_have_an_account(
    db: Database, cache: Cache, clock: FixedClock, domains: list[str]
) -> None:
    anyone = Accounts(db, cache, clock, settings())
    accounts = Accounts(db, cache, clock, settings(auth_email_domains=domains))
    await accounts.register("Me@X.com", PW)
    token, _ = await accounts.login(" me@x.COM ", PW)
    assert await accounts.authenticate(token) is not None
    await accounts.register("me@y.org", PW)
    for other in ("me@z.com", "me@a.x.com", "me@notx.com", "x.com@z.com"):
        old, _ = await anyone.register(other, PW)
        assert await anyone.authenticate(old) is not None  # cached from here on
        assert await accounts.authenticate(old) is None
        for attempt in (accounts.login, accounts.register):
            with pytest.raises(ValidationFailed, match=r"use your @x\.com or @y\.org email"):
                await attempt(other, PW)
