"""The server: routes, the admin token, error shape, rate limits, health and the lifespan."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fakeredis import FakeServer, aioredis
from fastapi import APIRouter, Depends, FastAPI, Request
from pydantic import ValidationError
from redis.exceptions import ConnectionError as RedisConnectionError

from lynxlib.cache import Cache
from lynxlib.core.clock import SystemClock
from lynxlib.core.errors import ConfigError, LLMCallError, LLMQuotaError
from lynxlib.core.log import JsonFormatter
from lynxlib.db import Database
from lynxlib.deps import Deps, Settings, build_deps
from lynxlib.llm import GatedLLM
from lynxlib.llm.fake import FakeLLM
from lynxlib.llm.usage import DbUsageSink
from lynxlib.web.app import create_app
from lynxlib.web.errors import install_error_handlers
from lynxlib.web.guards import DepsDep, client_ip, enforce, limited_body, require_admin_token

# Nothing listens on port 1, so every connection is refused.
UNREACHABLE = "postgresql://user:hunter2@127.0.0.1:1/nothing"

probe = APIRouter()


@probe.get("/open")
async def open_route(request: Request, deps: DepsDep) -> dict[str, str]:
    return {"ip": client_ip(request, deps)}


@probe.get("/admin", dependencies=[Depends(require_admin_token)])
async def admin_route() -> dict[str, bool]:
    return {"ok": True}


@probe.get("/limited")
async def limited_route(deps: DepsDep) -> dict[str, bool]:
    await enforce(deps, "probe", "someone", 1, 3600)
    return {"ok": True}


@probe.get("/boom")
async def boom_route() -> None:
    raise RuntimeError("the secret detail")


PROVIDER_BODY = "chat failed (quota): Quota exceeded for project_number:123456789"


@probe.get("/provider/{kind}")
async def provider_route(kind: str) -> None:
    raise (LLMQuotaError if kind == "quota" else LLMCallError)(PROVIDER_BODY)


@probe.get("/typed")
async def typed_route(n: int) -> dict[str, int]:
    return {"n": n}


@probe.get("/big")
async def big_route() -> dict[str, str]:
    return {"text": "x" * 5000}


class Broken:
    """A Redis client whose every call fails, like a stopped server."""

    def __getattr__(self, name: str) -> Any:
        async def fail(*a: Any, **k: Any) -> Any:
            raise RedisConnectionError("refused")

        return fail


def make_deps(db: Database, cache: Cache | None = None, **over: Any) -> Deps:
    settings = Settings(_env_file=None, **over)
    return Deps(settings, db, cache or Cache.disabled(), FakeLLM(), SystemClock())


def client_for(app: FastAPI) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


async def get(deps: Deps, path: str, **kwargs: Any) -> httpx.Response:
    async with client_for(create_app(deps, mounts=[("probe", probe)])) as client:
        return await client.get(path, **kwargs)


@pytest.fixture
async def unreachable() -> AsyncIterator[Database]:
    db = Database.from_settings(Settings(_env_file=None, database_url=UNREACHABLE))
    yield db
    await db.dispose()


# --- health ---------------------------------------------------------------------------------


async def test_health(db: Database) -> None:
    response = await get(make_deps(db), "/api/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "db": "ok", "redis": "off"}


async def test_health_reports_redis(db: Database) -> None:
    up = Cache(aioredis.FakeRedis(server=FakeServer(), decode_responses=True))
    assert (await get(make_deps(db, up), "/api/health")).json()["redis"] == "ok"
    down = await get(make_deps(db, Cache(Broken())), "/api/health")
    assert down.status_code == 200  # Redis is optional
    assert down.json() == {"status": "ok", "db": "ok", "redis": "down"}


async def test_health_with_the_database_down(
    unreachable: Database, caplog: pytest.LogCaptureFixture
) -> None:
    response = await get(make_deps(unreachable, Cache(Broken())), "/api/health")
    assert response.status_code == 503
    assert response.json() == {"status": "error", "db": "down", "redis": "down"}
    (record,) = [r for r in caplog.records if r.__dict__["lynx"][1] == "api.health_db_failed"]
    logged = record.__dict__["lynx"][2]["error"]
    # Under load the refusal can arrive as a timeout instead.
    assert any(word in logged.lower() for word in ("refused", "connect", "timeout"))
    assert "hunter2" not in JsonFormatter().format(record)


async def test_health_names_the_other_databases(db: Database, unreachable: Database) -> None:
    for other, state, status in ((db, "ok", 200), (unreachable, "down", 503)):
        async with client_for(create_app(make_deps(db), databases={"second": other})) as client:
            reply = await client.get("/api/health")
        assert reply.status_code == status
        assert reply.json()["db"] == "ok"
        assert reply.json()["databases"] == {"second": state}


# --- routes and errors ----------------------------------------------------------------------


async def test_routers_mount_under_api(db: Database) -> None:
    deps = make_deps(db)
    app = create_app(deps, mounts=[("probe", probe), ("second", probe)])
    async with client_for(app) as client:
        assert (await client.get("/api/probe/open")).status_code == 200
        assert (await client.get("/api/second/open")).status_code == 200
        assert (await client.get("/api/docs")).status_code == 200
        assert (await client.get("/api/openapi.json")).json()["info"]["title"] == "Lynx"


@pytest.mark.parametrize("prefixes", [[""], ["a/b"], ["/probe"], ["probe", "probe"]])
def test_bad_mount_prefixes_are_refused(prefixes: list[str]) -> None:
    deps = make_deps(Database.from_settings(Settings(_env_file=None, database_url=UNREACHABLE)))
    with pytest.raises(ValueError, match="mount prefix"):
        create_app(deps, mounts=[(p, probe) for p in prefixes])


async def test_errors_share_one_shape(db: Database) -> None:
    deps = make_deps(db)
    missing = await get(deps, "/api/nowhere")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"
    crashed = await get(deps, "/api/probe/boom")
    assert crashed.status_code == 500
    assert crashed.json() == {"error": {"code": "internal", "message": "internal server error"}}
    invalid = await get(deps, "/api/probe/typed?n=x")
    assert invalid.status_code == 422
    assert invalid.json()["error"]["details"][0]["loc"] == ["query", "n"]


@pytest.mark.parametrize(
    ("kind", "status", "code"), [("quota", 429, "llm_quota"), ("other", 502, "llm_error")]
)
async def test_provider_errors_stay_out_of_replies(
    db: Database, kind: str, status: int, code: str
) -> None:
    response = await get(make_deps(db), f"/api/probe/provider/{kind}")
    assert response.status_code == status
    message = "The language model is unavailable; try again later"
    assert response.json() == {"error": {"code": code, "message": message}}


async def test_gzip_and_cors(db: Database) -> None:
    deps = make_deps(db)
    origin = {"Origin": "http://localhost:5173", "Accept-Encoding": "gzip"}
    response = await get(deps, "/api/probe/big", headers=origin)
    assert response.headers["content-encoding"] == "gzip"
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert "access-control-allow-credentials" not in response.headers
    other = await get(deps, "/api/probe/big", headers={"Origin": "http://elsewhere.test"})
    assert "access-control-allow-origin" not in other.headers


# --- admin token ----------------------------------------------------------------------------


@pytest.mark.parametrize("token", ["", "   "])
async def test_admin_route_off_without_token(db: Database, token: str) -> None:
    deps = make_deps(db, admin_token=token)
    response = await get(deps, "/api/probe/admin", headers={"X-Admin-Token": token})
    assert response.status_code == 403
    assert response.json()["error"] == {
        "code": "forbidden",
        "message": "ADMIN_TOKEN is not set; this route is off",
    }


async def test_admin_token_checked(db: Database, caplog: pytest.LogCaptureFixture) -> None:
    deps = make_deps(db, admin_token="s3cret")
    for sent in (None, b"wrong", "é".encode()):
        headers = {} if sent is None else {"X-Admin-Token": sent}
        response = await get(deps, "/api/probe/admin", headers=headers)
        assert response.status_code == 401
        assert response.json()["error"] == {
            "code": "unauthorized",
            "message": "admin token required",
        }
        assert "www-authenticate" not in response.headers
    ok = await get(deps, "/api/probe/admin", headers={"X-Admin-Token": "s3cret"})
    assert ok.status_code == 200
    assert "s3cret" not in repr(deps) + caplog.text


async def test_admin_token_may_hold_any_characters(db: Database) -> None:
    deps = make_deps(db, admin_token="clé")
    headers = {"X-Admin-Token": "clé".encode()}
    assert (await get(deps, "/api/probe/admin", headers=headers)).status_code == 200


# --- rate limits and client address ---------------------------------------------------------


async def test_rate_limit_sets_retry_after(db: Database) -> None:
    deps = make_deps(db)
    assert (await get(deps, "/api/probe/limited")).status_code == 200
    refused = await get(deps, "/api/probe/limited")
    assert refused.status_code == 429
    assert refused.json()["error"]["code"] == "rate_limited"
    assert 1 <= int(refused.headers["retry-after"]) <= 3600


async def test_forwarded_ip_only_when_trusted(db: Database) -> None:
    async def ip(trust: bool, *forwarded: str) -> str:
        deps = make_deps(db, trust_proxy_headers=trust)
        headers = [("X-Forwarded-For", value) for value in forwarded]
        return str((await get(deps, "/api/probe/open", headers=headers)).json()["ip"])

    assert await ip(False, "203.0.113.9") == "127.0.0.1"
    assert await ip(True, "203.0.113.9") == "203.0.113.9"
    # The client can write anything first; only the proxy's own entry, the last, counts.
    assert await ip(True, "1.1.1.1, 203.0.113.9") == "203.0.113.9"
    assert await ip(True, "1.1.1.1", "203.0.113.9") == "203.0.113.9"
    assert await ip(True) == "127.0.0.1"
    assert await ip(True, "1.1.1.1, ") == "127.0.0.1"


# --- settings and wiring --------------------------------------------------------------------


def test_web_settings_read_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CORS_ORIGINS", "http://a.test, http://b.test")
    assert Settings(_env_file=None).cors_origins == ["http://a.test", "http://b.test"]


def test_build_deps_makes_no_connections() -> None:
    # The socket guard allows loopback, so a connection here would be refused, not blocked.
    deps = build_deps(Settings(_env_file=None, database_url=UNREACHABLE))
    assert isinstance(deps.llm, GatedLLM)
    assert deps.llm.cache is deps.cache
    assert isinstance(deps.llm.sink, DbUsageSink)
    assert deps.db.engine is not None
    assert deps.db.engine.pool.checkedin() == 0


@pytest.mark.parametrize(("level", "number"), [("debug", 10), ("WARNING", 30)])
def test_build_deps_sets_up_logging(level: str, number: int) -> None:
    build_deps(Settings(_env_file=None, database_url=UNREACHABLE, log_level=level))
    assert logging.getLogger("lynx").level == number
    assert any(isinstance(h.formatter, JsonFormatter) for h in logging.getLogger().handlers)


def test_build_deps_needs_a_database_unless_told_otherwise() -> None:
    with pytest.raises(ConfigError, match="DATABASE_URL"):
        build_deps(Settings(_env_file=None))
    deps = build_deps(Settings(_env_file=None, database_url=UNREACHABLE), database_optional=True)
    assert deps.db.engine is not None


async def test_without_a_database_the_server_runs_and_says_what_is_missing() -> None:
    async with build_deps(Settings(_env_file=None), database_optional=True) as deps:
        for use in (deps.db.session, deps.db.read, lambda: deps.db.exclusive("writer")):
            with pytest.raises(ConfigError, match="DATABASE_URL"):
                use()
        app = create_app(deps)
        transport = httpx.ASGITransport(app=app)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=transport, base_url="http://test") as client,
        ):
            reply = await client.get("/api/health")
    assert reply.status_code == 503
    assert reply.json() == {"status": "error", "db": "down", "redis": "off"}


def test_an_unknown_log_level_is_a_settings_error() -> None:
    with pytest.raises(ValidationError, match="use DEBUG, INFO, WARNING or ERROR"):
        Settings(_env_file=None, log_level="loud")


async def test_an_unexpected_error_is_logged_with_its_traceback(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    await get(make_deps(db), "/api/probe/boom")
    (record,) = [r for r in caplog.records if r.__dict__["lynx"][1] == "api.unhandled"]
    out = json.loads(JsonFormatter().format(record))
    assert out["path"] == "/api/probe/boom"
    assert "boom_route" in out["trace"]
    assert out["trace"].rstrip().endswith("RuntimeError: the secret detail")


def test_secrets_stay_out_of_repr() -> None:
    settings = Settings(
        _env_file=None,
        database_url=UNREACHABLE,
        redis_url="redis://:redis-pass@127.0.0.1:1/0",
        llm_api_keys="chat-key-one,chat-key-two",
        llm_embed_api_keys="embed-key",
        admin_token="admin-s3cret",
    )
    deps = build_deps(settings)
    shown = " ".join([repr(settings), str(settings), repr(deps), str(deps)])
    for secret in ("hunter2", "redis-pass", "chat-key", "embed-key", "admin-s3cret"):
        assert secret not in shown


# --- lifespan -------------------------------------------------------------------------------


class Recorder:
    """Stands in for the database, the cache and the LLM, and notes what the server does."""

    def __init__(self, fail: str = "") -> None:
        self.events: list[str] = []
        self.fail = fail
        self.warmed_twice = asyncio.Event()
        self.warmed_thrice = asyncio.Event()

    def _note(self, event: str) -> None:
        self.events.append(event)
        if event == self.fail:
            raise RuntimeError(event)

    async def warm(self, n: int) -> None:
        earlier = self.events.count("warm")
        if earlier >= 1:
            self.warmed_twice.set()
        if earlier >= 2:
            self.warmed_thrice.set()
        self._note("warm")

    def prepare(self) -> None:
        self._note("prepare")

    async def aclose(self) -> None:
        self._note("close llm")

    async def dispose(self) -> None:
        self._note("close db")

    async def close(self) -> None:
        self._note("close cache")


def recorded_app(rec: Recorder, db_keep_warm_s: float = 0.01) -> FastAPI:
    settings = Settings(_env_file=None, db_keep_warm_s=db_keep_warm_s)
    stand_in: Any = rec
    return create_app(Deps(settings, stand_in, stand_in, stand_in, SystemClock()))


@pytest.mark.parametrize("fail", ["", "prepare", "close llm", "close db", "close cache"])
async def test_lifespan_warms_prepares_and_closes(fail: str) -> None:
    rec = Recorder(fail)
    app = recorded_app(rec)
    async with app.router.lifespan_context(app):
        async with asyncio.timeout(5):
            await rec.warmed_twice.wait()
    assert "prepare" in rec.events
    assert rec.events[-3:] == ["close llm", "close db", "close cache"]
    assert not any("_keep_warm" in repr(t) for t in asyncio.all_tasks())


async def test_other_databases_are_kept_warm_and_closed() -> None:
    main, second, third = Recorder(), Recorder(fail="close db"), Recorder()
    stand_in: Any = main
    others: Any = {"second": second, "third": third}
    deps = Deps(Settings(_env_file=None, db_keep_warm_s=0.01), *[stand_in] * 3, SystemClock())
    app = create_app(deps, databases=others)
    async with app.router.lifespan_context(app), asyncio.timeout(5):
        for one in (main, second, third):
            await one.warmed_twice.wait()
    assert second.events[-1] == third.events[-1] == "close db"  # one failure stops no other


@pytest.mark.parametrize("every", [0, -1])
async def test_keep_warm_can_be_turned_off(every: float) -> None:
    rec = Recorder()
    app = recorded_app(rec, db_keep_warm_s=every)
    async with app.router.lifespan_context(app):
        await asyncio.sleep(0.05)
    assert rec.events.count("warm") == 1  # the one at startup


async def test_keep_warm_survives_a_failed_touch() -> None:
    rec = Recorder(fail="warm")
    app = recorded_app(rec)
    async with app.router.lifespan_context(app), asyncio.timeout(5):
        await rec.warmed_thrice.wait()  # startup, then two rounds of the loop


async def test_server_starts_without_a_database(
    unreachable: Database, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, "lynx")
    app = create_app(make_deps(unreachable))
    async with app.router.lifespan_context(app), client_for(app) as client:
        assert (await client.get("/api/health")).status_code == 503
    assert "db.warm_failed" in [r.__dict__["lynx"][1] for r in caplog.records]


async def test_a_silent_database_is_given_up_on(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, "lynx")
    # The system completes the TCP handshake for a listening socket; nothing ever answers.
    with socket.create_server(("127.0.0.1", 0)) as silent:
        url = f"postgresql://user:hunter2@127.0.0.1:{silent.getsockname()[1]}/nothing"
        settings = Settings(_env_file=None, database_url=url, db_connect_timeout_s=0.2)
        db = Database.from_settings(settings)
        app = create_app(make_deps(db))
        started = time.monotonic()
        async with asyncio.timeout(10):  # without the bound, the driver waits a minute
            async with app.router.lifespan_context(app), client_for(app) as client:
                response = await client.get("/api/health")
        assert time.monotonic() - started < 2
    assert response.status_code == 503
    assert response.json() == {"status": "error", "db": "down", "redis": "off"}
    assert "db.warm_failed" in [r.__dict__["lynx"][1] for r in caplog.records]


# --- body size ------------------------------------------------------------------------------


def body_client(handled: list[int]) -> httpx.AsyncClient:
    small = APIRouter(route_class=limited_body(100))

    @small.post("/typed")
    async def typed(body: dict[str, str]) -> dict[str, int]:
        handled.append(1)
        return {"fields": len(body)}

    outer = APIRouter()
    outer.include_router(small)
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(outer, prefix="/x")
    return client_for(app)


async def test_a_body_up_to_the_limit_is_read() -> None:
    handled: list[int] = []
    exact = b'{"a": "' + b"x" * 91 + b'"}'
    assert len(exact) == 100
    async with body_client(handled) as client:
        headers = {"Content-Type": "application/json"}
        reply = await client.post("/x/typed", content=exact, headers=headers)
        assert (reply.status_code, reply.json()) == (200, {"fields": 1})
        over = await client.post("/x/typed", content=exact + b" ", headers=headers)
    assert over.status_code == 413
    assert over.json()["error"]["code"] == "too_large"
    assert handled == [1]


async def test_a_body_of_unstated_length_is_not_read_past_the_limit() -> None:
    handled: list[int] = []
    sent: list[int] = []

    async def endless() -> AsyncIterator[bytes]:
        for n in range(1000):
            sent.append(n)
            yield b"x" * 60

    async with body_client(handled) as client:
        reply = await client.post(
            "/x/typed", content=endless(), headers={"Content-Type": "application/json"}
        )
    assert reply.status_code == 413
    assert handled == []
    assert len(sent) <= 3


@pytest.mark.parametrize("length", ["nonsense", "-5"])
async def test_a_false_content_length_does_not_get_around_the_limit(length: str) -> None:
    async with body_client([]) as client:
        headers = {"Content-Type": "application/json", "Content-Length": length}
        reply = await client.post("/x/typed", content=b"x" * 101, headers=headers)
    assert reply.status_code == 413
