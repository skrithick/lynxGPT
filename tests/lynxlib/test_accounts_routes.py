"""The account routes over HTTP: paths, answers, and who may call them."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from lynxlib.accounts.routes import BODY_BYTES, router
from lynxlib.accounts.service import MAX_PROFILE_BYTES
from lynxlib.cache import Cache
from lynxlib.core.clock import FixedClock
from lynxlib.db import Database
from lynxlib.deps import Deps, Settings
from lynxlib.llm.fake import FakeLLM
from lynxlib.web.app import create_app

PW = "correct horse"
NEW_PW = "brand new password"


@pytest.fixture
def deps(db: Database) -> Deps:
    # A window so long that no test run straddles its end.
    settings = Settings(_env_file=None, scrypt_n=2**10, rate_auth_window_s=10**9)
    return Deps(settings, db, Cache.disabled(), FakeLLM(), FixedClock())


@pytest.fixture
async def client(deps: Deps) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(deps, mounts=[("auth", router())])
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test/api/auth/") as c:
        yield c


async def sign_in(client: httpx.AsyncClient, path: str = "login", password: str = PW) -> Any:
    reply = await client.post(path, json={"email": "Me@example.com", "password": password})
    assert reply.status_code == (201 if path == "register" else 200), reply.text
    return reply.json()


def bearer(session: Any) -> dict[str, str]:
    return {"Authorization": f"Bearer {session['token']}"}


async def test_register_login_and_logout(client: httpx.AsyncClient) -> None:
    new = await sign_in(client, "register")
    assert set(new) == {"token", "user"}
    user = {"id": new["user"]["id"], "email": "me@example.com", "profile": {}, "is_admin": False}
    assert new["user"] == user
    session = await sign_in(client)
    assert session["user"] == user
    assert (await client.get("me", headers=bearer(session))).json() == user
    out = await client.post("logout", headers=bearer(session))
    assert (out.status_code, out.content) == (204, b"")
    assert (await client.get("me", headers=bearer(session))).status_code == 401
    assert (await client.get("me", headers=bearer(new))).status_code == 200


async def test_the_profile_is_changed_and_the_user_returned(client: httpx.AsyncClient) -> None:
    new = await sign_in(client, "register")
    reply = await client.patch("me", json={"profile": {"year": 3}}, headers=bearer(new))
    assert reply.json() == new["user"] | {"profile": {"year": 3}}
    assert (await client.get("me", headers=bearer(new))).json() == reply.json()


async def test_the_password_is_changed(client: httpx.AsyncClient) -> None:
    new, other = await sign_in(client, "register"), await sign_in(client)
    body = {"current_password": "not this one", "new_password": NEW_PW}
    wrong = await client.post("me/password", json=body, headers=bearer(new))
    assert wrong.status_code == 401
    body["current_password"] = PW
    done = await client.post("me/password", json=body, headers=bearer(new))
    assert (done.status_code, done.content) == (204, b"")
    assert (await client.get("me", headers=bearer(new))).status_code == 200
    assert (await client.get("me", headers=bearer(other))).status_code == 401
    await sign_in(client, password=NEW_PW)


async def test_the_account_is_deleted(client: httpx.AsyncClient) -> None:
    new = await sign_in(client, "register")
    for password, status in (("not this one", 401), (PW, 204)):
        reply = await client.request(
            "DELETE", "me", json={"password": password}, headers=bearer(new)
        )
        assert reply.status_code == status
    assert (await client.get("me", headers=bearer(new))).status_code == 401


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "logout", None),
        ("GET", "me", None),
        ("PATCH", "me", {"profile": {}}),
        ("POST", "me/password", {"current_password": PW, "new_password": NEW_PW}),
        ("DELETE", "me", {"password": PW}),
    ],
)
async def test_the_rest_needs_a_session(
    client: httpx.AsyncClient, method: str, path: str, body: Any
) -> None:
    for headers in ({}, {"Authorization": "Bearer nonsense"}):
        reply = await client.request(method, path, json=body, headers=headers)
        assert reply.status_code == 401
        assert reply.json()["error"]["code"] == "unauthorized"


async def test_attempts_are_limited_per_address(client: httpx.AsyncClient, deps: Deps) -> None:
    deps.settings.rate_auth_per_ip = 2
    await sign_in(client, "register")
    await sign_in(client)
    for path in ("register", "login"):
        reply = await client.post(path, json={"email": "me@example.com", "password": PW})
        assert reply.status_code == 429


async def test_large_bodies_are_refused_but_the_largest_profile_fits(
    client: httpx.AsyncClient,
) -> None:
    headers = bearer(await sign_in(client, "register"))
    text = "é" * ((MAX_PROFILE_BYTES - 20) // 6)  # each is stored as six characters
    kept = await client.patch("me", json={"profile": {"about": text}}, headers=headers)
    assert kept.status_code == 200
    big = {"email": "a@example.com", "password": "x" * BODY_BYTES}
    assert (await client.post("login", json=big)).status_code == 413


async def test_the_answers_are_described(client: httpx.AsyncClient) -> None:
    schema = (await client.get("http://test/api/openapi.json")).json()
    assert set(schema["components"]["schemas"]["UserOut"]["properties"]) == {
        "id", "email", "profile", "is_admin",
    }  # fmt: skip
    assert {p for p in schema["paths"] if "/auth/" in p} == {
        f"/api/auth/{p}" for p in ("register", "login", "logout", "me", "me/password")
    }
