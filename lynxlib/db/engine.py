"""Database handle: a small warm pool, transactional write sessions and autocommit reads."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from typing import Any, NoReturn, cast

from sqlalchemy import event, text
from sqlalchemy.exc import DisconnectionError
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from lynxlib.core.errors import ConfigError, Conflict
from lynxlib.core.log import get_logger
from lynxlib.db.settings import URL_NOT_SET, DbSettings

log = get_logger("db")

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


async def _release(conn: AsyncConnection) -> None:
    """End the lock's transaction, which frees the lock, and give the connection back."""
    try:
        await conn.rollback()
    except Exception as exc:  # the connection is gone, and the lock with it
        log.warning("db.lock_lost", "A lock's connection was lost", error=type(exc).__name__)
        await conn.invalidate()
    await conn.close()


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
        self._held: set[str] = set()  # `exclusive` names, where there is no engine

    @classmethod
    def from_settings(cls, s: DbSettings, url: str | None = None) -> Database:
        engine = create_async_engine(
            s.require_url(url),
            connect_args={"timeout": s.db_connect_timeout_s},
            pool_size=s.db_pool_size,
            max_overflow=s.db_max_overflow,
            pool_recycle=1800,
            pool_use_lifo=True,  # reuse the freshest connection, so fewer of them need a ping
            hide_parameters=True,  # a failed statement's error must not log what it held
        )
        _ping_when_idle(engine)
        ro = engine.execution_options(isolation_level="AUTOCOMMIT")
        return cls(
            async_sessionmaker(engine, expire_on_commit=False),
            async_sessionmaker(ro, expire_on_commit=False),
            engine,
        )

    @classmethod
    def unconfigured(cls) -> Database:
        """Stands in where no URL is set: every use raises a `ConfigError` that names it."""
        return _Unconfigured()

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

    @asynccontextmanager
    async def exclusive(self, name: str) -> AsyncIterator[None]:
        """Hold `name` for the block, against every process that uses this database.

        Raises `Conflict` at once if it is held. It takes one pooled connection until the block
        ends. A database without an engine (`for_connection`) holds the name against users of
        this object alone.
        """
        busy = f"{name} is already running"
        if self.engine is None:
            if name in self._held:
                raise Conflict(busy)
            self._held.add(name)
            try:
                yield
            finally:
                self._held.discard(name)
            return
        conn = await self.engine.connect()
        try:
            # The one transaction that stays open during slow work: the lock has to last as long
            # as that work, and a transaction's lock, unlike a session's, holds through a pooler
            # and frees itself if the process dies. It writes nothing. SET LOCAL ends with it.
            await conn.execute(text("SET LOCAL idle_in_transaction_session_timeout = 0"))
            lock = text("SELECT pg_try_advisory_xact_lock(hashtextextended(:name, 0))")
            if not await conn.scalar(lock, {"name": name}):
                raise Conflict(busy)
            yield
        finally:
            await asyncio.shield(_release(conn))  # a second cancellation must not stop this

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

    async def at_once[T](self, *work: Coroutine[Any, Any, T]) -> list[T]:
        """The results of reads that do not depend on each other, run side by side, in their order.
        If one fails, the others are stopped and its error is raised.

        Each takes a connection of its own; on a test's single shared one they run in turn.
        """
        if self.engine is None:
            results = []
            try:
                for one in work:
                    results.append(await one)
            finally:
                for one in work:
                    one.close()  # those never started
            return results
        tasks = [asyncio.ensure_future(one) for one in work]
        try:
            return list(await asyncio.gather(*tasks))
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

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


def _refuse() -> NoReturn:
    raise ConfigError(URL_NOT_SET)


class _Unconfigured(Database):
    def __init__(self) -> None:
        maker = cast("async_sessionmaker[AsyncSession]", _refuse)
        super().__init__(maker, maker)

    def exclusive(self, name: str) -> NoReturn:
        _refuse()  # not the in-process lock of a database without an engine
