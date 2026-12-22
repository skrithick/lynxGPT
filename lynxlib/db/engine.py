"""Database handle: a small warm pool, transactional write sessions and autocommit reads."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Coroutine
from typing import Any

from sqlalchemy import event, text
from sqlalchemy.exc import DisconnectionError
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from lynxlib.core.errors import ConfigError
from lynxlib.db.settings import DbSettings

# A ping is three round trips and a request checks out twice, so at a hosted database's latency
# pinging every checkout costs over a second per request. Only a connection left idle gets one.
PING_AFTER_IDLE_S = 30.0


def _ping_when_idle(engine: AsyncEngine) -> None:
    """Replace a connection that dropped while idle, such as during a long task or a sleep."""

    @event.listens_for(engine.sync_engine, "checkin")
    def note_use(_conn: Any, record: Any) -> None:
        record.info["last_used"] = time.monotonic()

    @event.listens_for(engine.sync_engine, "checkout")
    def ping(conn: Any, record: Any, _proxy: Any) -> None:
        used = record.info.get("last_used")
        if used is None or time.monotonic() - used < PING_AFTER_IDLE_S:
            return
        try:
            engine.dialect.do_ping(conn)
        except Exception as exc:
            raise DisconnectionError(str(exc)) from exc  # the pool retries on a new connection


class Database:
    def __init__(
        self,
        write: async_sessionmaker[AsyncSession],
        read: async_sessionmaker[AsyncSession],
        engine: AsyncEngine | None = None,
    ) -> None:
        self._write = write
        self._read = read
        self.engine = engine
        self._pending: set[asyncio.Task[Any]] = set()

    @classmethod
    def from_settings(cls, s: DbSettings, url: str | None = None) -> Database:
        url = url or s.database_url
        if not url:
            raise ConfigError("DATABASE_URL is not set (add it to .env)")
        engine = create_async_engine(
            url,
            pool_size=s.db_pool_size,
            max_overflow=s.db_max_overflow,
            pool_recycle=1800,
            pool_use_lifo=True,  # reuse the freshest connection, so fewer of them need a ping
        )
        _ping_when_idle(engine)
        ro = engine.execution_options(isolation_level="AUTOCOMMIT")
        return cls(
            async_sessionmaker(engine, expire_on_commit=False),
            async_sessionmaker(ro, expire_on_commit=False),
            engine,
        )

    @classmethod
    def for_connection(cls, conn: AsyncConnection) -> Database:
        """Bind everything to one connection; commits become savepoints (test rollback)."""
        maker = async_sessionmaker(
            bind=conn, expire_on_commit=False, join_transaction_mode="create_savepoint"
        )
        return cls(maker, maker)

    def session(self) -> AsyncSession:
        """Write session; use `async with db.session() as s, s.begin():`."""
        return self._write()

    def read(self) -> AsyncSession:
        """Autocommit session for reads: no BEGIN/COMMIT round trips."""
        return self._read()

    async def background(self, work: Coroutine[Any, Any, Any]) -> asyncio.Task[Any] | None:
        """Start a write nobody should wait for; `dispose` waits for it instead.

        A test's single shared connection can't run two things at once, so there it runs inline.
        """
        if self.engine is None:
            await work
            return None
        task = asyncio.create_task(work)
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)
        return task

    async def warm(self, n: int) -> None:
        """Touch n connections at once, so a request never waits behind a slow new one."""
        engine = self.engine
        if engine is None or n <= 0:
            return

        async def touch() -> None:
            async with engine.connect() as c:
                await c.execute(text("SELECT 1"))

        await asyncio.gather(*(touch() for _ in range(n)))

    async def dispose(self) -> None:
        if self._pending:
            await asyncio.gather(*self._pending, return_exceptions=True)
        if self.engine is not None:
            await self.engine.dispose()
