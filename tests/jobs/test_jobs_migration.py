"""The tables the app's migration makes."""

from __future__ import annotations

import asyncio

from sqlalchemy.ext.asyncio import AsyncConnection

from conftest import has_row_level_security, schema_differences
from lynxlib.db import migrate

TABLES = (
    "sites", "scraper_versions", "scrape_runs", "review_items", "users", "sessions",
    "saved_searches", "digest_log", "job_sites", "job_texts", "jobs", "job_changes",
    "job_labels", "inbox_marks",
)  # fmt: skip


async def test_the_tables(fresh_url: str, fresh: AsyncConnection) -> None:
    await asyncio.to_thread(migrate.upgrade, fresh_url)
    assert await fresh.run_sync(schema_differences) == []
    for table in TABLES:
        assert await has_row_level_security(fresh, table), table
