"""FastAPI application factory."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Collection, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from starlette.middleware.gzip import GZipMiddleware

from lynxlib.core.log import get_logger
from lynxlib.db import Database
from lynxlib.deps import Deps
from lynxlib.telemetry import Gauge, measure
from lynxlib.web.errors import install_error_handlers
from lynxlib.web.guards import DepsDep
from lynxlib.web.requests import RequestLog

log = get_logger("web")

health_router = APIRouter(tags=["health"])


async def _state(db: Database, name: str = "main") -> str:
    try:
        async with db.read() as s:
            await s.execute(text("SELECT 1"))
    except Exception as exc:
        # The driver's own error, without the SQL and SQLAlchemy's help link.
        cause = getattr(exc, "orig", None) or exc
        log.error("api.health_db_failed", "Database check failed", db=name, error=repr(cause))
        return "down"
    return "ok"


@health_router.get("/health")
async def health(deps: DepsDep, request: Request) -> JSONResponse:
    """503 when a database is down. Redis is optional, so its state never fails the check."""
    others: Mapping[str, Database] = request.app.state.databases
    db = await _state(deps.db)
    states = {name: await _state(other, name) for name, other in others.items()}
    redis = "off"
    if deps.cache.configured:
        redis = "ok" if await deps.cache.ping() else "down"
    ok = {db, *states.values()} == {"ok"}
    named = {"databases": states} if states else {}
    return JSONResponse(
        {"status": "ok" if ok else "error", "db": db, "redis": redis, **named},
        status_code=200 if ok else 503,
    )


def _health(deps: Deps, databases: Mapping[str, Database]) -> Gauge:
    """Which databases answer, for monitoring: 1 or 0 each."""

    async def read() -> dict[str, float]:
        states = {f"db_{name}": await _state(db, name) == "ok" for name, db in databases.items()}
        if deps.cache.configured:
            states["redis"] = await deps.cache.ping()
        return {name: int(ok) for name, ok in states.items()}

    return read


async def _prepare_llm(deps: Deps) -> None:
    try:
        await asyncio.to_thread(deps.llm.prepare)
    except Exception as exc:
        log.warning("llm.prepare_failed", "Could not prepare the LLM client", error=repr(exc))


async def _warm(deps: Deps, databases: Iterable[Database], event: str) -> None:
    """Warm each; one that cannot be reached is logged, for `/api/health` to report."""
    done = await asyncio.gather(
        *(db.warm(deps.settings.db_warm_connections) for db in databases), return_exceptions=True
    )
    for problem in done:
        if isinstance(problem, Exception):
            log.warning(event, "Could not warm a database's pool", error=repr(problem))


async def _keep_warm(deps: Deps, databases: Collection[Database]) -> None:
    """A new connection to a hosted database takes seconds, and an idle one needs a ping.

    `DB_KEEP_WARM_S` of zero or less turns this off.
    """
    while deps.settings.db_keep_warm_s > 0:
        await asyncio.sleep(deps.settings.db_keep_warm_s)
        await _warm(deps, databases, "db.keep_warm_failed")


def create_app(
    deps: Deps,
    *,
    mounts: Sequence[tuple[str, APIRouter]] = (),
    databases: Mapping[str, Database] | None = None,
    gauges: Mapping[str, Gauge] | None = None,
) -> FastAPI:
    """The server, with each mounted router under `/api/<prefix>`.

    `databases` are those that routers use beside `deps.db`, by name: they too are kept warm,
    reported by `/api/health` and closed with the server. `gauges` are sizes to report by
    `<app>.<what>`; they are read only while monitoring is on, as is one of the health.
    """
    others = dict(databases or {})
    every = [deps.db, *others.values()]

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await _warm(deps, every, "db.warm_failed")
        prepare = asyncio.create_task(_prepare_llm(deps))
        keep_warm = asyncio.create_task(_keep_warm(deps, every))
        watching = asyncio.create_task(
            measure(
                {"server.health": _health(deps, {"main": deps.db, **others}), **(gauges or {})},
                deps.settings.telemetry_every_s if deps.telemetry else 0,
            )
        )
        try:
            yield
        finally:
            keep_warm.cancel()
            watching.cancel()
            # `prepare` runs in a thread, which cannot be cancelled: let it finish, or it
            # could open clients after they were closed.
            await asyncio.gather(prepare, keep_warm, watching, return_exceptions=True)
            await deps.aclose()
            for name, db in others.items():
                try:
                    await db.dispose()
                except Exception as exc:
                    log.warning("db.close_failed", "Could not close", db=name, error=repr(exc))

    app = FastAPI(
        title="Lynx", lifespan=lifespan, docs_url="/api/docs", openapi_url="/api/openapi.json"
    )
    app.state.deps = deps
    app.state.databases = others
    app.add_middleware(GZipMiddleware, minimum_size=deps.settings.gzip_min_bytes)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=deps.settings.cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    if deps.telemetry:
        app.add_middleware(RequestLog, names={prefix for prefix, _ in mounts})
    install_error_handlers(app)
    app.include_router(health_router, prefix="/api")
    prefixes: set[str] = set()
    for prefix, router in mounts:
        if not prefix or "/" in prefix or prefix in prefixes:
            # Otherwise one router's routes would shadow another's.
            raise ValueError(f"mount prefix {prefix!r} must be a plain name, used once")
        prefixes.add(prefix)
        app.include_router(router, prefix=f"/api/{prefix}")
    return app
