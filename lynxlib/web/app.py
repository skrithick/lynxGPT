"""FastAPI application factory."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from starlette.middleware.gzip import GZipMiddleware

from lynxlib.core.log import get_logger
from lynxlib.deps import Deps
from lynxlib.web.errors import install_error_handlers
from lynxlib.web.guards import DepsDep

log = get_logger("web")

_URL = re.compile(r"[a-z][a-z0-9+.-]*://\S+", re.I)

health_router = APIRouter(tags=["health"])


@health_router.get("/health")
async def health(deps: DepsDep) -> JSONResponse:
    """503 when the database is down. Redis is optional, so its state never fails the check."""
    db = "ok"
    try:
        async with deps.db.read() as s:
            await s.execute(text("SELECT 1"))
    except Exception as exc:
        db = "down"
        # The driver's own error, without SQLAlchemy's help link; no URL is ever logged.
        cause = getattr(exc, "orig", None) or exc
        log.error(
            "api.health_db_failed",
            "Database check failed",
            error=_URL.sub("<url>", repr(cause)),
        )
    redis = "off"
    if deps.cache.configured:
        redis = "ok" if await deps.cache.ping() else "down"
    ok = db == "ok"
    return JSONResponse(
        {"status": "ok" if ok else "error", "db": db, "redis": redis},
        status_code=200 if ok else 503,
    )


async def _prepare_llm(deps: Deps) -> None:
    try:
        await asyncio.to_thread(deps.llm.prepare)
    except Exception as exc:
        log.warning("llm.prepare_failed", "Could not prepare the LLM client", error=repr(exc))


async def _keep_warm(deps: Deps) -> None:
    """A new connection to a hosted database takes seconds, and an idle one needs a ping."""
    while True:
        await asyncio.sleep(deps.settings.db_keep_warm_s)
        try:
            await deps.db.warm(deps.settings.db_warm_connections)
        except Exception as exc:
            log.warning("db.keep_warm_failed", "Could not touch the pool", error=repr(exc))


async def _close(deps: Deps) -> None:
    """Close what the server holds open; one failure does not leave the rest open."""
    # The LLM goes first and the database before the cache: nothing closed is needed again.
    for part, close in (
        ("llm", deps.llm.aclose),
        ("db", deps.db.dispose),
        ("cache", deps.cache.close),
    ):
        try:
            await close()
        except Exception as exc:
            log.warning("api.close_failed", "Could not close", part=part, error=repr(exc))


def create_app(deps: Deps, *, mounts: Sequence[tuple[str, APIRouter]] = ()) -> FastAPI:
    """The server, with each mounted router under `/api/<prefix>`."""

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            await deps.db.warm(deps.settings.db_warm_connections)
        except Exception as exc:  # serve anyway, so that /api/health can report it
            log.warning("db.warm_failed", "Could not reach the database", error=repr(exc))
        prepare = asyncio.create_task(_prepare_llm(deps))
        keep_warm = asyncio.create_task(_keep_warm(deps))
        try:
            yield
        finally:
            keep_warm.cancel()
            # `prepare` runs in a thread, which cannot be cancelled: let it finish, or it
            # could open clients after they were closed.
            await asyncio.gather(prepare, keep_warm, return_exceptions=True)
            await _close(deps)

    app = FastAPI(
        title="Lynx", lifespan=lifespan, docs_url="/api/docs", openapi_url="/api/openapi.json"
    )
    app.state.deps = deps
    app.add_middleware(GZipMiddleware, minimum_size=deps.settings.gzip_min_bytes)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=deps.settings.cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )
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
