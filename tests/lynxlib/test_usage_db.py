"""Saved LLM usage and the migrations that make its table.

These tests commit, so they never use the configured test database. They start a server of their
own, give each test a new database in it, and let the server's directory go with the run.
"""

from __future__ import annotations

import argparse
import asyncio
import socket
import subprocess
import sys
import time
import traceback
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Connection, make_url, text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from conftest import MaskedUrl
from lynxlib import cli
from lynxlib.db import Base, Database, DbSettings, migrate, normalize_url
from lynxlib.deps import Settings, build_deps
from lynxlib.llm import Purpose, UsageRecord
from lynxlib.llm.usage import DbUsageSink

RECORD = UsageRecord(
    purpose=Purpose.AGENT,
    model="m",
    input_tokens=5,
    output_tokens=2,
    estimated_input_tokens=4,
    budget=10,
    ok=True,
    at=datetime(2026, 1, 5, 12, 0, tzinfo=UTC),
)
INSERT = (
    "INSERT INTO llm_usage (id, purpose, model, input_tokens, output_tokens,"
    " estimated_input_tokens, ok, created_at) VALUES (1, 'chat', 'old', 1, 1, 1, true, now())"
)


@pytest.fixture(scope="module")
def own_server(tmp_path_factory: pytest.TempPathFactory) -> MaskedUrl:
    import pixeltable_pgserver

    server = pixeltable_pgserver.get_server(
        tmp_path_factory.mktemp("migrations"), cleanup_mode="delete"
    )
    return MaskedUrl(normalize_url(server.get_uri()))


@pytest.fixture
async def fresh_url(own_server: str) -> MaskedUrl:
    """A new, empty database on this module's server."""
    name = f"lynx_{uuid.uuid4().hex}"
    admin = create_async_engine(own_server, isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text(f'CREATE DATABASE "{name}"'))
    await admin.dispose()
    url = make_url(own_server).set(database=name)
    return MaskedUrl(url.render_as_string(hide_password=False))


@pytest.fixture
async def fresh(fresh_url: str) -> AsyncIterator[AsyncConnection]:
    engine = create_async_engine(fresh_url, isolation_level="AUTOCOMMIT")
    async with engine.connect() as conn:
        # The extension the models' tables need, as in the `engine` fixture.
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        yield conn
    await engine.dispose()


def _unreachable_url(password: str = "x") -> str:
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    return f"postgresql+asyncpg://nobody:{password}@127.0.0.1:{port}/none"


async def _has_row_level_security(conn: AsyncConnection, table: str = "llm_usage") -> bool:
    query = "SELECT relrowsecurity FROM pg_class WHERE oid = to_regclass(:table)"
    return bool(await conn.scalar(text(query), {"table": table}))


def _differences(conn: Connection) -> list[object]:
    context = MigrationContext.configure(conn, opts={"compare_type": True})
    return list(compare_metadata(context, Base.metadata))


async def test_migrations_build_the_schema_twice(fresh_url: str, fresh: AsyncConnection) -> None:
    await asyncio.to_thread(migrate.upgrade, fresh_url)
    await asyncio.to_thread(migrate.upgrade, fresh_url)
    assert await _has_row_level_security(fresh)
    assert await _has_row_level_security(fresh, "alembic_version")
    assert await fresh.run_sync(_differences) == []


async def test_an_existing_usage_table_is_kept_and_other_tables_are_ignored(
    fresh_url: str, fresh: AsyncConnection
) -> None:
    await fresh.run_sync(Base.metadata.create_all)
    await fresh.execute(text(INSERT))
    await fresh.execute(text("CREATE TABLE someone_elses (n int)"))
    # `-x url=` as typed on the command line, in the form dashboards show
    url = fresh_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    config = Config(migrate.ALEMBIC_INI, cmd_opts=argparse.Namespace(x=[f"url={url}"]))
    await asyncio.to_thread(command.upgrade, config, "head")
    assert await fresh.scalar(text("SELECT model FROM llm_usage")) == "old"
    assert await _has_row_level_security(fresh)
    await asyncio.to_thread(command.check, config)  # raises if it would change anything


async def test_db_upgrade_runs_from_any_directory(
    fresh_url: str,
    fresh: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("DATABASE_URL", fresh_url)
    monkeypatch.chdir(tmp_path)
    assert await cli.run_cli(["db", "upgrade"], [migrate.register]) == 0
    out, err = capsys.readouterr()
    assert out == "Database is up to date\n"
    assert fresh_url not in out + err
    assert await _has_row_level_security(fresh)


async def test_usage_rows_are_saved_in_the_background(fresh_url: str) -> None:
    await asyncio.to_thread(migrate.upgrade, fresh_url)
    database = Database.from_settings(DbSettings(), url=fresh_url)
    await DbUsageSink(database).record(RECORD)
    await database.dispose()
    async with database.read() as s:
        row = (await s.execute(text("SELECT * FROM llm_usage"))).mappings().one()
    await database.dispose()
    assert {k: v for k, v in row.items() if k != "id"} == {
        "purpose": "agent",
        "model": "m",
        "input_tokens": 5,
        "output_tokens": 2,
        "estimated_input_tokens": 4,
        "ok": True,
        "created_at": RECORD.at,
    }


async def test_a_command_that_closes_its_dependencies_keeps_its_usage(fresh_url: str) -> None:
    await asyncio.to_thread(migrate.upgrade, fresh_url)

    async def handler(_args: argparse.Namespace) -> int:
        async with build_deps(Settings(database_url=fresh_url)) as deps:
            await deps.llm.sink.record(RECORD)  # type: ignore[attr-defined]
        return 0

    def register(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
        sub.add_parser("use").set_defaults(handler=handler)

    # In a loop of its own, as `lynx` runs: its end cancels whatever is still writing.
    assert await asyncio.to_thread(asyncio.run, cli.run_cli(["use"], [register])) == 0
    database = Database.from_settings(DbSettings(), url=fresh_url)
    async with database.read() as s:
        assert await s.scalar(text("SELECT count(*) FROM llm_usage")) == 1
    await database.dispose()


async def test_usage_write_failures_are_only_logged(caplog: pytest.LogCaptureFixture) -> None:
    broken = Database.from_settings(DbSettings(), url=_unreachable_url())
    await DbUsageSink(broken).record(RECORD)
    await broken.dispose()
    assert "Could not save LLM usage" in caplog.messages


def test_the_usage_module_does_not_load_sqlalchemy() -> None:
    check = "import sys, lynxlib.llm.usage; sys.exit('sqlalchemy' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", check], check=False).returncode == 0


PERCENT_PASSWORD = "hun%40ter%252"


def test_a_percent_in_the_password_passes_the_config_and_is_not_shown() -> None:
    # Refused by the port, so the URL was read whole.
    with pytest.raises(OSError) as raised:
        migrate.upgrade(_unreachable_url(PERCENT_PASSWORD))
    assert "hun" not in "".join(traceback.format_exception(raised.value))


async def test_migrations_give_up_on_a_silent_database(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_CONNECT_TIMEOUT_S", "0.2")
    # The system completes the TCP handshake for a listening socket; nothing ever answers.
    with socket.create_server(("127.0.0.1", 0)) as silent:
        url = f"postgresql+asyncpg://u:p@127.0.0.1:{silent.getsockname()[1]}/none"
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            await asyncio.to_thread(migrate.upgrade, url)
    assert time.monotonic() - started < 5  # without the bound, the driver waits a minute


async def _failed_upgrade(
    url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> str:
    """What `lynx db upgrade` prints when it fails: one line, without the URL or password."""
    monkeypatch.setenv("DATABASE_URL", url)
    assert await cli.run_cli(["db", "upgrade"], [migrate.register]) == 1
    out, err = capsys.readouterr()
    assert not out
    assert err.startswith("error: database upgrade failed: ")
    assert err.count("\n") == 1
    assert url not in err
    assert "hun" not in err
    return err


async def test_an_unreachable_server_is_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    await _failed_upgrade(_unreachable_url(PERCENT_PASSWORD), monkeypatch, capsys)


async def test_a_refusal_from_the_server_is_one_line(
    own_server: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    url = make_url(own_server).set(database="no_such_database")
    err = await _failed_upgrade(url.render_as_string(hide_password=False), monkeypatch, capsys)
    assert "no_such_database" in err


async def test_an_unknown_revision_is_one_line(
    fresh_url: str,
    fresh: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    await fresh.execute(text("CREATE TABLE alembic_version (version_num varchar(32) NOT NULL)"))
    await fresh.execute(text("INSERT INTO alembic_version VALUES ('0004')"))
    assert "0004" in await _failed_upgrade(fresh_url, monkeypatch, capsys)
