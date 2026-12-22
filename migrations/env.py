"""Alembic environment (async).

The URL comes from the caller (`config.attributes`), from `-x url=`, or from DATABASE_URL.
"""

from __future__ import annotations

import asyncio
from typing import Any

from alembic import context
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

# Every module that defines tables, so that `Base.metadata` is complete. Add new ones here.
import lynxlib.llm.models  # noqa: F401
from lynxlib.db import Base, DbSettings

target_metadata = Base.metadata


def include_object(
    obj: Any, name: str | None, type_: str, reflected: bool, compare_to: Any
) -> bool:
    """Only compare tables that are mapped here.

    A database may be shared with tables that something else creates. Without this filter,
    `alembic revision --autogenerate` would propose dropping them.
    """
    if type_ == "table":
        return name in target_metadata.tables
    table = getattr(obj, "table", None)
    if table is not None:
        return table.name in target_metadata.tables
    return True


def _url() -> str:
    url = context.config.attributes.get("url") or context.get_x_argument(as_dictionary=True).get(
        "url"
    )
    # Through the settings either way, so a URL pasted from a dashboard works.
    settings = DbSettings(database_url=url) if url else DbSettings()
    return settings.require_url()


def _run(conn: Connection) -> None:
    context.configure(
        connection=conn,
        target_metadata=target_metadata,
        compare_type=True,
        include_object=include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


async def _main() -> None:
    engine = create_async_engine(_url())
    try:
        async with engine.connect() as conn:
            await conn.run_sync(_run)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    context.configure(
        url=_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        include_object=include_object,
    )
    with context.begin_transaction():
        context.run_migrations()
else:
    asyncio.run(_main())
