"""Shared fixtures: a safe environment, a socket guard and a throwaway Postgres."""

from __future__ import annotations

import contextlib
import logging
import os
import socket
import uuid
from asyncio.proactor_events import BaseProactorEventLoop
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from dotenv import dotenv_values
from sqlalchemy import Connection, make_url, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

# The tables that the migrations create.
import jobs.models  # noqa: F401
import lynxlib.accounts.models
import lynxlib.alerts.models
import lynxlib.llm.models
import lynxlib.retrieval.models
import lynxlib.review.models  # noqa: F401
import nitt.models  # noqa: F401
from jobs.settings import JobSettings
from lynxlib.core.log import JsonFormatter
from lynxlib.db import Base, Database, normalize_url
from lynxlib.db.settings import SUPABASE_HOSTS
from lynxlib.deps import Settings
from nitt.settings import NittSettings

# Taken before any test module is imported: the other blocks' tables get their migration with the
# first app that uses them. `engine` creates those too, for the tests that import them.
_MIGRATED = frozenset(Base.metadata.tables)

# --- environment: nothing from the developer's shell or env files reaches a test ----------


def _real_database_urls() -> list[str]:
    """Every database the apps could be using. Only the guard below may see these."""
    files = [Path(__file__).resolve().parents[1] / ".env"]
    if "LYNX_ENV_FILE" in os.environ:
        files.append(Path(os.environ["LYNX_ENV_FILE"]))
    sources: list[dict[str, str | None]] = [dict(os.environ)]
    sources += [dotenv_values(f, encoding="utf-8-sig") for f in files if f.is_file()]
    names = {"DATABASE_URL", "NITT_DATABASE_URL"}
    return [v for s in sources for k, v in s.items() if k.upper() in names and v]


_REAL_DATABASE_URLS = _real_database_urls()
os.environ["LYNX_ENV_FILE"] = os.devnull
# Every block's own settings go too: a developer's model, budget or bucket must not change a
# result, nor their key reach a test.
for _name in [
    n
    for n in os.environ
    if n.lower() in {*Settings.model_fields, *JobSettings.model_fields, *NittSettings.model_fields}
]:
    del os.environ[_name]


def _identities(url: str) -> set[tuple[object, ...]]:
    """What a URL points at, however it is spelled."""
    parsed = make_url(normalize_url(url))
    host = str(parsed.query.get("host") or parsed.host or "").lower().rstrip(".")
    # A host starting with "/" is a unix socket directory, so a server on this machine.
    if host in ("", "localhost", "::1", "0.0.0.0") or host.startswith(("127.", "/")):
        host = "localhost"
    port = int(str(parsed.query.get("port") or parsed.port or 5432))
    name = parsed.database or parsed.username or ""
    found: set[tuple[object, ...]] = {(host, port, name)}
    if host.endswith(SUPABASE_HOSTS):
        # A project is reachable directly (db.<ref>) and through a pooler (user postgres.<ref>).
        direct = host.startswith("db.")
        ref = host.split(".")[1] if direct else (parsed.username or "").partition(".")[2]
        if ref:
            found.add(("supabase", ref, name))
    return found


def same_database(a: str, b: str) -> bool:
    return bool(_identities(a) & _identities(b))


def is_real_database(test_url: str | None, real_urls: list[str]) -> bool:
    """Whether TEST_DATABASE_URL points at a real database. Unset, the run makes its own server."""
    return bool(test_url) and any(same_database(str(test_url), real) for real in real_urls)


class MaskedUrl(str):
    """A database URL that pytest can print: its `repr` hides the password."""

    def __repr__(self) -> str:
        url = make_url(self)
        if "password" in url.query:
            url = url.update_query_dict({"password": "***"})
        return repr(url.render_as_string(hide_password=True))


# --- network guard: loopback, unix sockets and the test database only ---------------------

_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex
_real_getaddrinfo = socket.getaddrinfo
_real_proactor_connect = BaseProactorEventLoop.sock_connect

_allowed_names = {"localhost", "127.0.0.1", "::1"}
_allowed_ips = {"127.0.0.1", "::1"}


class NetworkBlocked(RuntimeError):
    pass


def _check(sock: socket.socket, address: Any) -> None:
    if sock.family == getattr(socket, "AF_UNIX", None):
        return
    host = address[0] if isinstance(address, tuple) else str(address)
    if host in _allowed_ips or host.startswith("127."):
        return
    raise NetworkBlocked(f"test tried to open a network connection to {address!r}")


def _guarded_connect(self: socket.socket, address: Any) -> None:
    _check(self, address)
    _real_connect(self, address)


def _guarded_connect_ex(self: socket.socket, address: Any) -> int:
    _check(self, address)
    return _real_connect_ex(self, address)


async def _guarded_proactor_connect(
    self: BaseProactorEventLoop, sock: socket.socket, address: Any
) -> Any:
    """asyncio on Windows connects without calling `socket.connect`."""
    _check(sock, address)
    return await _real_proactor_connect(self, sock, address)


def _guarded_getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
    name = host.decode() if isinstance(host, bytes) else host
    if name is not None and name not in _allowed_names and not str(name).startswith("127."):
        raise NetworkBlocked(f"test tried to resolve {name!r}")
    return _real_getaddrinfo(host, *args, **kwargs)


def pytest_configure(config: pytest.Config) -> None:
    os.environ["LLM_ENABLED"] = "false"
    test_url = os.environ.get("TEST_DATABASE_URL")
    host = None
    if test_url:
        with contextlib.suppress(ValueError):  # `db_url` reports an unreadable URL
            host = make_url(normalize_url(test_url)).host
    if host:
        _allowed_names.add(host)
        with contextlib.suppress(OSError):  # the first database test reports it
            _allowed_ips.update(str(info[4][0]) for info in _real_getaddrinfo(host, None))
    socket.socket.connect = _guarded_connect  # type: ignore[assignment,method-assign]
    socket.socket.connect_ex = _guarded_connect_ex  # type: ignore[assignment,method-assign]
    socket.getaddrinfo = _guarded_getaddrinfo
    BaseProactorEventLoop.sock_connect = _guarded_proactor_connect  # type: ignore[method-assign]


# --- logging: what a test configures or adds does not outlive it --------------------------

_LOGGERS = ("lynx", "lynx.test", "httpx", "httpcore", "openai")
_SERVER_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")


@pytest.fixture(autouse=True)
def _restore_logging() -> Iterator[None]:
    root = logging.getLogger()
    level = root.level
    loggers = [logging.getLogger(name) for name in _LOGGERS + _SERVER_LOGGERS]
    saved = [(lg, lg.level, lg.propagate, lg.handlers[:]) for lg in loggers]
    yield
    for lg, was_level, propagate, handlers in saved:
        lg.setLevel(was_level)
        lg.propagate, lg.handlers[:] = propagate, handlers
    # The root's other handlers are pytest's own, which change between a test's phases.
    root.setLevel(level)
    for handler in [h for h in root.handlers if isinstance(h.formatter, JsonFormatter)]:
        root.removeHandler(handler)


# --- database: TEST_DATABASE_URL, or a private server for this run ------------------------


@pytest.fixture(scope="session")
def db_url(tmp_path_factory: pytest.TempPathFactory) -> MaskedUrl:
    configured = os.environ.get("TEST_DATABASE_URL")
    url = configured
    if not url:
        import pixeltable_pgserver

        server = pixeltable_pgserver.get_server(
            tmp_path_factory.mktemp("pg"), cleanup_mode="delete"
        )
        url = server.get_uri()
    # No traceback from here: pytest prints arguments, and a URL carries its password.
    try:
        normalized = normalize_url(url)
        real = is_real_database(configured, _REAL_DATABASE_URLS)
    except Exception:
        pytest.exit("Unreadable database URL; check TEST_DATABASE_URL and DATABASE_URL", 2)
    if real:
        pytest.exit("Refusing to run tests against DATABASE_URL; change TEST_DATABASE_URL", 2)
    return MaskedUrl(normalized)


@pytest.fixture(scope="session")
async def engine(db_url: str) -> AsyncIterator[AsyncEngine]:
    eng = create_async_engine(db_url)
    async with eng.begin() as conn:
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        await conn.run_sync(Base.metadata.create_all)
    yield eng
    await eng.dispose()


@pytest.fixture
async def db(engine: AsyncEngine) -> AsyncIterator[Database]:
    """Everything in the test runs inside one transaction that is rolled back."""
    async with engine.connect() as conn:
        trans = await conn.begin()
        try:
            yield Database.for_connection(conn)
        finally:
            await trans.rollback()


# --- migrations: they commit, so each test gets a new database on a private server ---------


@pytest.fixture(scope="session")
def own_server(tmp_path_factory: pytest.TempPathFactory) -> MaskedUrl:
    import pixeltable_pgserver

    server = pixeltable_pgserver.get_server(
        tmp_path_factory.mktemp("migrations"), cleanup_mode="delete"
    )
    return MaskedUrl(normalize_url(server.get_uri()))


@pytest.fixture
async def fresh_url(own_server: str) -> MaskedUrl:
    """A new, empty database on the migration tests' server."""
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


async def has_row_level_security(conn: AsyncConnection, table: str = "llm_usage") -> bool:
    query = "SELECT relrowsecurity FROM pg_class WHERE oid = to_regclass(:table)"
    return bool(await conn.scalar(text(query), {"table": table}))


def schema_differences(conn: Connection) -> list[object]:
    def migrated(name: str | None, type_: str, _parents: object) -> bool:
        return type_ != "table" or name in _MIGRATED

    def ours(obj: Any, name: str | None, type_: str, _reflected: bool, _other: object) -> bool:
        return migrated(name, type_, None)

    context = MigrationContext.configure(
        conn, opts={"compare_type": True, "include_name": migrated, "include_object": ours}
    )
    return list(compare_metadata(context, Base.metadata))
