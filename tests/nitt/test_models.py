"""NITT's tables are those the earlier backend made, and migration 0003 keeps them.

The migrations commit, so these use new databases on a private server (see conftest.py).
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import AsyncIterator

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from conftest import has_row_level_security, schema_differences
from lynxlib.db import Base, migrate
from nitt.models import Notice, NoticeVersion, SitePage

TABLES = ("notice", "noticeversion", "sitepage")

# What SQLModel made for the models of the earlier backend.
EARLIER_DDL = (
    """CREATE TABLE notice (
        id SERIAL NOT NULL,
        canonical_url VARCHAR NOT NULL,
        title VARCHAR NOT NULL,
        published_at TIMESTAMP WITHOUT TIME ZONE,
        current_hash VARCHAR NOT NULL,
        version_count INTEGER NOT NULL,
        first_seen_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
        last_checked_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
        PRIMARY KEY (id)
    )""",
    "CREATE UNIQUE INDEX ix_notice_canonical_url ON notice (canonical_url)",
    """CREATE TABLE noticeversion (
        id SERIAL NOT NULL,
        notice_id INTEGER NOT NULL,
        version_no INTEGER NOT NULL,
        content_hash VARCHAR NOT NULL,
        raw_snapshot_key VARCHAR NOT NULL,
        text VARCHAR NOT NULL,
        created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
        PRIMARY KEY (id),
        CONSTRAINT uq_notice_version UNIQUE (notice_id, version_no),
        FOREIGN KEY(notice_id) REFERENCES notice (id)
    )""",
    "CREATE INDEX ix_noticeversion_notice_id ON noticeversion (notice_id)",
    """CREATE TABLE sitepage (
        id SERIAL NOT NULL,
        url VARCHAR NOT NULL,
        title VARCHAR,
        content_type VARCHAR NOT NULL,
        snapshot_key VARCHAR NOT NULL,
        content_hash VARCHAR NOT NULL,
        last_scraped_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
        PRIMARY KEY (id)
    )""",
    "CREATE UNIQUE INDEX ix_sitepage_url ON sitepage (url)",
)

ROWS = (
    "INSERT INTO notice (canonical_url, title, current_hash, version_count, first_seen_at,"
    " last_checked_at) VALUES ('https://www.nitt.edu/n/1', 'Fees', 'h1', 1, now(), now())",
    "INSERT INTO noticeversion (notice_id, version_no, content_hash, raw_snapshot_key, text,"
    " created_at) VALUES (1, 1, 'h1', 'notices/h1.pdf', 'pay', now())",
    "INSERT INTO sitepage (url, content_type, snapshot_key, content_hash, last_scraped_at)"
    " VALUES ('https://www.nitt.edu/p', 'html', 'pages/p.html', 'h2', now())",
)

# What the earlier backend's notifications.sql did, run by hand on Supabase.
EARLIER_NOTIFICATIONS = (
    "ALTER TABLE public.notice ENABLE ROW LEVEL SECURITY",
    "REVOKE ALL ON public.notice FROM anon, authenticated",
    "GRANT SELECT (id, title, canonical_url, published_at, first_seen_at) ON public.notice"
    " TO anon, authenticated",
    'CREATE POLICY "notices are public" ON public.notice FOR SELECT TO anon, authenticated'
    " USING (true)",
    "ALTER PUBLICATION supabase_realtime ADD TABLE public.notice",
)

SHAPE = (
    "SELECT table_name, column_name, data_type, is_nullable, column_default"
    " FROM information_schema.columns WHERE table_name = ANY(:tables) ORDER BY 1, 2",
    "SELECT tablename, indexname, indexdef FROM pg_indexes"
    " WHERE tablename = ANY(:tables) ORDER BY 1, 2",
    "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) FROM pg_constraint"
    " WHERE conrelid::regclass::text = ANY(:tables) ORDER BY 1, 2",
)


async def shape(conn: AsyncConnection) -> list[list[tuple[object, ...]]]:
    return [
        [tuple(row) for row in await conn.execute(text(query), {"tables": list(TABLES)})]
        for query in SHAPE
    ]


async def run(conn: AsyncConnection, statements: tuple[str, ...]) -> None:
    for statement in statements:
        await conn.execute(text(statement))


async def upgrade(url: str) -> None:
    await asyncio.to_thread(migrate.upgrade, url)


async def downgrade(url: str, revision: str) -> None:
    config = Config(migrate.ALEMBIC_INI, cmd_opts=argparse.Namespace(x=[f"url={url}"]))
    await asyncio.to_thread(command.downgrade, config, revision)


@pytest.fixture
async def supabase(fresh: AsyncConnection) -> AsyncIterator[None]:
    """Supabase's roles, publication and default grants. Roles belong to the whole server, which
    other migration tests share, so they are removed again."""
    await run(
        fresh,
        (
            "CREATE ROLE anon",
            "CREATE ROLE authenticated",
            "GRANT USAGE ON SCHEMA public TO anon, authenticated",
            "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO anon, authenticated",
            "CREATE PUBLICATION supabase_realtime",
        ),
    )
    try:
        yield
    finally:
        await run(
            fresh,
            (
                "RESET ROLE",
                "DROP OWNED BY anon, authenticated",
                "DROP ROLE anon",
                "DROP ROLE authenticated",
            ),
        )


async def published(conn: AsyncConnection) -> list[str]:
    query = "SELECT tablename FROM pg_publication_tables WHERE pubname = 'supabase_realtime'"
    return list(await conn.scalars(text(query)))


async def check_what_a_browser_may_do(conn: AsyncConnection) -> None:
    for role in ("anon", "authenticated"):
        await conn.execute(text(f"SET ROLE {role}"))
        query = "SELECT id, title, canonical_url, published_at, first_seen_at FROM notice"
        assert [row.title for row in await conn.execute(text(query))] == ["Fees"]
        for refused in (
            "SELECT current_hash FROM notice",
            "SELECT * FROM notice",
            "UPDATE notice SET title = 'x'",
            "DELETE FROM notice",
            "SELECT id FROM noticeversion",
            "SELECT id FROM sitepage",
        ):
            with pytest.raises(DBAPIError, match="permission denied"):
                await conn.execute(text(refused))
        await conn.execute(text("RESET ROLE"))


def test_the_tables_are_registered() -> None:
    assert [m.__tablename__ for m in (Notice, NoticeVersion, SitePage)] == list(TABLES)
    assert set(TABLES) <= set(Base.metadata.tables)


async def test_an_empty_database_gets_the_tables_of_the_earlier_backend(
    fresh_url: str, fresh: AsyncConnection
) -> None:
    await run(fresh, EARLIER_DDL)
    earlier = await shape(fresh)
    await run(fresh, ("DROP TABLE noticeversion, notice, sitepage",))

    await upgrade(fresh_url)

    assert await shape(fresh) == earlier
    assert await fresh.run_sync(schema_differences) == []
    for table in TABLES:
        assert await has_row_level_security(fresh, table)


async def test_existing_tables_and_rows_are_kept(fresh_url: str, fresh: AsyncConnection) -> None:
    await run(fresh, EARLIER_DDL + ROWS)
    earlier = await shape(fresh)

    await upgrade(fresh_url)
    await downgrade(fresh_url, "0002")  # leaves the tables: they may be older than the migration
    await upgrade(fresh_url)

    assert await shape(fresh) == earlier
    assert await fresh.run_sync(schema_differences) == []
    for table in TABLES:
        assert await fresh.scalar(text(f"SELECT count(*) FROM {table}")) == 1
        assert await has_row_level_security(fresh, table)


async def test_a_browser_reads_notices_on_supabase(
    fresh_url: str, fresh: AsyncConnection, supabase: None
) -> None:
    await upgrade(fresh_url)
    await run(fresh, ROWS)
    await check_what_a_browser_may_do(fresh)
    assert await published(fresh) == ["notice"]


async def test_a_database_that_had_notifications_set_up(
    fresh_url: str, fresh: AsyncConnection, supabase: None
) -> None:
    await run(fresh, EARLIER_DDL + ROWS + EARLIER_NOTIFICATIONS)
    await upgrade(fresh_url)
    await downgrade(fresh_url, "0002")
    await upgrade(fresh_url)
    await check_what_a_browser_may_do(fresh)
    assert await published(fresh) == ["notice"]


async def test_supabase_roles_without_the_realtime_publication(
    fresh_url: str, fresh: AsyncConnection, supabase: None
) -> None:
    await run(fresh, ("DROP PUBLICATION supabase_realtime",))
    await upgrade(fresh_url)
    await run(fresh, ROWS)
    await check_what_a_browser_may_do(fresh)


async def test_without_supabase_roles_nothing_is_granted_or_published(
    fresh_url: str, fresh: AsyncConnection
) -> None:
    await run(fresh, ("CREATE PUBLICATION supabase_realtime",))
    await upgrade(fresh_url)
    assert await published(fresh) == []
    assert await fresh.scalar(text("SELECT count(*) FROM pg_policies")) == 0
