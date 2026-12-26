from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from conftest import MaskedUrl, NetworkBlocked, is_real_database, same_database
from lynxlib.core.errors import ConfigError, Conflict
from lynxlib.db import Database, DbSettings, normalize_url
from lynxlib.db import engine as engine_module

POOLER = "aws-0-ap.pooler.supabase.com"


def test_dashboard_url_is_normalised() -> None:
    url = f"postgresql://postgres.ref:p%40ss@{POOLER}:5432/postgres?sslmode=require"
    assert normalize_url(url) == (
        f"postgresql+asyncpg://postgres.ref:p%40ss@{POOLER}:5432/postgres?ssl=require"
    )
    assert DbSettings(_env_file=None, database_url=url).database_url == normalize_url(url)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("", ""),
        ("sqlite:///x.db?sslmode=require", "sqlite:///x.db?sslmode=require"),
        ("postgres://u:p@127.0.0.1:5/d", "postgresql+asyncpg://u:p@127.0.0.1:5/d"),
        ("postgresql://u:p@h/d?sslmode=disable", "postgresql+asyncpg://u:p@h/d?ssl=disable"),
        ("postgresql:///d?host=/run/pg", "postgresql+asyncpg:///d?host=/run/pg"),
        ("postgresql://u:@/d?host=/run/pg", "postgresql+asyncpg://u:@/d?host=/run/pg"),
        ("postgresql://u:a?b#c@h:6543/d", "postgresql+asyncpg://u:a?b#c@h:6543/d"),
    ],
)
def test_other_urls_keep_everything_but_the_driver(url: str, expected: str) -> None:
    assert normalize_url(url) == expected


@pytest.mark.parametrize("query", ["", "?sslmode=disable", "?ssl=prefer"])
def test_supabase_always_uses_tls(query: str) -> None:
    url = f"postgresql://u:p@db.ref.supabase.co:5432/postgres{query}"
    assert normalize_url(url) == (
        "postgresql+asyncpg://u:p@db.ref.supabase.co:5432/postgres?ssl=require"
    )


def test_supabase_keeps_a_stricter_mode() -> None:
    url = f"postgresql://u:p@{POOLER}/postgres?application_name=x&sslmode=verify-full"
    assert normalize_url(url).endswith("?application_name=x&ssl=verify-full")


def test_transaction_pooler_is_rejected_without_printing_the_password() -> None:
    with pytest.raises(ValidationError) as err:
        DbSettings(
            _env_file=None,
            database_url="postgresql://u:hunter2@x.pooler.supabase.com:6543/postgres",
        )
    assert "session pooler" in str(err.value) and "hunter2" not in str(err.value)


def test_unreadable_url_is_rejected_without_printing_the_password() -> None:
    with pytest.raises(ValidationError) as err:
        DbSettings(_env_file=None, database_url="postgresql://u:hunter2@h:54x2/postgres")
    assert "DATABASE_URL" in str(err.value) and "hunter2" not in str(err.value)


def test_missing_url_names_the_setting() -> None:
    with pytest.raises(ConfigError, match="DATABASE_URL"):
        Database.from_settings(DbSettings(_env_file=None, database_url=""))


@pytest.mark.parametrize(
    ("real", "test"),
    [
        ("postgresql://u:p@localhost/app", "postgres://o:q@127.0.0.1:5432/app?sslmode=disable"),
        ("postgresql://u:p@DB.Example.com./app", "postgresql+asyncpg://u:p@db.example.com/app"),
        ("postgresql://app:p@h:5432", "postgresql://app:p@h/app"),
        (
            "postgresql://postgres:p@db.ref.supabase.co:5432/postgres",
            f"postgresql://postgres.ref:p@{POOLER}:5432/postgres",
        ),
    ],
)
def test_guard_sees_through_spelling(real: str, test: str) -> None:
    assert same_database(test, real)


def test_guard_treats_a_unix_socket_as_localhost() -> None:
    socketed = "postgresql://u:p@/app?host=/var/run/postgresql"
    assert same_database(socketed, "postgresql://u:p@localhost/app")


def test_guard_applies_only_to_a_configured_test_database() -> None:
    real = ["postgresql://u:p@localhost:5432/postgres"]
    # What the run's own server looks like on Linux: the same spelling as the real one above.
    private = "postgresql://postgres:@/postgres?host=/tmp/pg"
    assert same_database(private, real[0])
    assert not is_real_database(None, real)  # no TEST_DATABASE_URL: the run makes its own server
    assert is_real_database(private, real)


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+asyncpg://u:s3cret@localhost:5432/app",
        "postgresql+asyncpg://u@/app?host=/run/pg&password=s3cret",
    ],
)
def test_test_database_url_does_not_show_its_password(url: str) -> None:
    masked = MaskedUrl(url)
    assert masked == url and str(masked) == url and f"{masked}" == url
    assert "s3cret" not in repr(masked) and "app" in repr(masked)


@pytest.mark.parametrize(
    "other",
    [
        "postgresql://u:p@localhost:5433/app",
        "postgresql://u:p@localhost/app_test",
        "postgresql://u:p@other/app",
    ],
)
def test_guard_allows_a_different_database(other: str) -> None:
    assert not same_database(other, "postgresql://u:p@localhost/app")


async def test_network_guard_covers_asyncio_connections() -> None:
    with pytest.raises(NetworkBlocked):
        await asyncio.wait_for(asyncio.open_connection("192.0.2.1", 9), 2)


async def test_vector_extension_is_available(db: Database) -> None:
    async with db.read() as s:
        assert await s.scalar(text("SELECT '[1,2]'::vector <=> '[1,2]'::vector")) == 0


async def test_commit_in_a_test_session_stays_on_the_shared_connection(db: Database) -> None:
    async with db.session() as s, s.begin():
        await s.execute(text("CREATE TEMP TABLE kept (n int)"))
        await s.execute(text("INSERT INTO kept VALUES (1)"))
    async with db.read() as s:
        assert await s.scalar(text("SELECT n FROM kept")) == 1


async def _pooled(db_url: str, size: int) -> AsyncIterator[Database]:
    settings = DbSettings(_env_file=None, db_pool_size=size, db_max_overflow=0)
    database = Database.from_settings(settings, url=db_url)
    yield database
    await database.dispose()


@pytest.fixture
async def pooled(db_url: str) -> AsyncIterator[Database]:
    async for database in _pooled(db_url, 1):
        yield database


@pytest.fixture
async def pooled_five(db_url: str) -> AsyncIterator[Database]:
    async for database in _pooled(db_url, 5):
        yield database


async def _kill_pooled_connection(pooled: Database, killer: AsyncEngine) -> int:
    assert pooled.engine is not None
    async with pooled.engine.connect() as c:
        pid = int((await c.execute(text("SELECT pg_backend_pid()"))).scalar_one())
    async with killer.connect() as k:
        await k.execute(text("SELECT pg_terminate_backend(:p)"), {"p": pid})
    return pid


async def test_connection_that_dropped_while_idle_is_replaced(
    pooled: Database, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid = await _kill_pooled_connection(pooled, engine)
    monkeypatch.setattr(engine_module, "PING_AFTER_IDLE_S", 0.0)
    assert pooled.engine is not None
    async with pooled.engine.connect() as c:
        assert (await c.execute(text("SELECT pg_backend_pid()"))).scalar_one() != pid


async def test_connection_in_recent_use_gets_no_ping(
    pooled: Database, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dead connection is handed out unchecked: that is the round trips being saved."""
    await _kill_pooled_connection(pooled, engine)
    monkeypatch.setattr(engine_module, "PING_AFTER_IDLE_S", 3600.0)
    assert pooled.engine is not None
    with pytest.raises(DBAPIError):
        async with pooled.engine.connect() as c:
            await c.execute(text("SELECT 1"))


async def test_background_work_does_not_block_and_dispose_waits_for_it(pooled: Database) -> None:
    started, release = asyncio.Event(), asyncio.Event()
    finished: list[bool] = []

    async def work() -> None:
        started.set()
        await release.wait()
        finished.append(True)

    await pooled.background(work())
    await started.wait()
    assert not finished
    asyncio.get_running_loop().call_soon(release.set)
    await pooled.dispose()
    assert finished == [True]


async def test_background_work_runs_inline_on_a_shared_connection(db: Database) -> None:
    finished: list[bool] = []

    async def work() -> None:
        finished.append(True)

    assert await db.background(work()) is None
    assert finished == [True]


async def test_reads_at_once_run_side_by_side_in_order(pooled_five: Database) -> None:
    other = asyncio.Event()

    async def first() -> int:
        await other.wait()  # only set by the second
        async with pooled_five.read() as s:
            return int(await s.scalar(text("SELECT 1")) or 0)

    async def second() -> int:
        other.set()
        return 2

    assert await asyncio.wait_for(pooled_five.at_once(first(), second()), 30) == [1, 2]


async def test_one_failed_read_stops_the_others(pooled_five: Database) -> None:
    stopped: list[bool] = []

    async def slow() -> None:
        try:
            await asyncio.sleep(60)
        finally:
            stopped.append(True)

    async def fail() -> None:
        await asyncio.sleep(0)
        raise Conflict("no")

    with pytest.raises(Conflict):
        await asyncio.wait_for(pooled_five.at_once(slow(), fail()), 30)
    assert stopped == [True]


async def test_reads_at_once_take_turns_on_a_shared_connection(db: Database) -> None:
    order: list[str] = []

    async def read(name: str) -> str:
        order.append(f"{name} starts")
        async with db.read() as s:
            await s.execute(text("SELECT 1"))
        order.append(f"{name} ends")
        return name

    assert await db.at_once(read("a"), read("b")) == ["a", "b"]
    assert order == ["a starts", "a ends", "b starts", "b ends"]


async def test_warm_touches_separate_connections(pooled_five: Database) -> None:
    await pooled_five.warm(4)
    assert pooled_five.engine is not None
    assert pooled_five.engine.pool.checkedin() == 4  # type: ignore[attr-defined]


def test_a_failed_statement_does_not_show_its_values() -> None:
    url = "postgresql://u:p@localhost/x"
    db = Database.from_settings(DbSettings(_env_file=None, database_url=url))
    assert db.engine is not None and db.engine.sync_engine.hide_parameters


# --- one holder at a time -------------------------------------------------------------------------


@pytest.fixture
async def other_process(db_url: str) -> AsyncIterator[Database]:
    """A second `Database`, as another process would have."""
    async for database in _pooled(db_url, 2):
        yield database


async def _is_free(db: Database, name: str) -> bool:
    try:
        async with db.exclusive(name):
            return True
    except Conflict:
        return False


async def test_a_held_name_is_refused_at_once(
    pooled_five: Database, other_process: Database
) -> None:
    async with pooled_five.exclusive("x"):
        for db in (pooled_five, other_process):
            with pytest.raises(Conflict, match=r"^x is already running$"):
                async with db.exclusive("x"):
                    pass
        async with other_process.exclusive("y"):
            pass
    assert await _is_free(other_process, "x")


async def test_the_name_is_free_again_after_an_exception(
    pooled: Database, other_process: Database
) -> None:
    with pytest.raises(ValueError, match="boom"):
        async with pooled.exclusive("x"):
            raise ValueError("boom")
    assert await _is_free(other_process, "x")


async def test_the_name_is_free_again_after_cancellation(
    pooled: Database, other_process: Database
) -> None:
    held = asyncio.Event()

    async def work() -> None:
        async with pooled.exclusive("x"):
            held.set()
            await asyncio.sleep(60)

    task = asyncio.create_task(work())
    waiting = asyncio.create_task(held.wait())
    await asyncio.wait({task, waiting}, return_when=asyncio.FIRST_COMPLETED)
    if task.done():
        waiting.cancel()
        task.result()  # it never got the lock: show why
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await _is_free(other_process, "x")
    assert pooled.engine is not None
    assert pooled.engine.pool.checkedout() == 0  # type: ignore[attr-defined]


async def test_the_lock_outlives_the_idle_timeout_and_leaves_it_as_it_was(
    pooled: Database, other_process: Database
) -> None:
    async with pooled.session() as s, s.begin():
        await s.execute(text("SET idle_in_transaction_session_timeout = '100ms'"))
    async with pooled.exclusive("x"):
        await asyncio.sleep(0.4)
        assert not await _is_free(other_process, "x")
    async with pooled.read() as s:  # the pool's only connection: the one that held the lock
        assert await s.scalar(text("SHOW idle_in_transaction_session_timeout")) == "100ms"


def _events(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.lynx[1] for r in caplog.records if hasattr(r, "lynx")]


async def _kill_lock_holder(killer: AsyncEngine) -> None:
    holders = text(
        "SELECT pg_terminate_backend(pid, 5000) FROM pg_locks WHERE locktype = 'advisory'"
        " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
    )
    async with killer.connect() as c:
        assert (await c.execute(holders)).scalars().all() == [True]


async def test_a_lost_lock_connection_does_not_hide_the_error_of_the_work(
    pooled: Database, engine: AsyncEngine, caplog: pytest.LogCaptureFixture
) -> None:
    async def work() -> None:
        async with pooled.exclusive("x"):
            await _kill_lock_holder(engine)
            raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        await work()
    assert pooled.engine is not None
    assert pooled.engine.pool.checkedout() == 0  # type: ignore[attr-defined]
    assert await _is_free(pooled, "x")
    assert "db.lock_lost" in _events(caplog)


async def test_work_that_finished_is_not_failed_by_a_lost_lock_connection(
    pooled: Database, engine: AsyncEngine, caplog: pytest.LogCaptureFixture
) -> None:
    async with pooled.exclusive("x"):
        await _kill_lock_holder(engine)
    assert await _is_free(pooled, "x")
    assert "db.lock_lost" in _events(caplog)


async def test_exclusive_on_a_shared_connection(db: Database) -> None:
    async with db.exclusive("x"):
        with pytest.raises(Conflict, match="x is already running"):
            async with db.exclusive("x"):
                pass
        async with db.exclusive("y"):
            pass
        assert not await _is_free(db, "x")  # the refusal above did not free it
    with pytest.raises(ValueError, match="boom"):
        async with db.exclusive("x"):
            raise ValueError("boom")
    assert await _is_free(db, "x")
