"""Reading the change log with a record type alone, for apps that search their records elsewhere.

With a `SearchType`, use `search.queries`: its `recent_changes` checks what a person typed, then
calls the one here.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import select

from lynxlib.db import Database
from lynxlib.records.record import RecordType
from lynxlib.registry.models import Site


async def recent_changes(
    db: Database,
    kind: RecordType,
    *,
    columns: Sequence[str],
    change: str | None = None,
    site: str | None = None,
    since: datetime | None = None,
    limit: int,
) -> list[dict[str, Any]]:
    """The change log, newest first, each entry with its record's `columns` as they are now.

    `id` is the entry's own, `record_id` the record's. `change` is "added", "updated" or
    "removed"; `site` is a slug.
    """
    table, log = kind.table, kind.change_model
    statement = (
        select(
            log.id,
            log.record_id,
            log.kind,
            log.reactivated,
            log.diff,
            log.created_at,
            *(table.c[c] for c in columns),
            Site.slug.label("site"),
        )
        .select_from(log)
        .join(table, table.c.id == log.record_id)
        .join(Site, Site.id == log.site_id)
        .order_by(log.created_at.desc(), log.id.desc())
        .limit(limit)
    )
    if change:
        statement = statement.where(log.kind == change)
    if site:
        statement = statement.where(Site.slug == site)
    if since:
        statement = statement.where(log.created_at >= since)
    async with db.read() as s:
        return [dict(row) for row in (await s.execute(statement)).mappings()]


async def record_changes(
    db: Database, kind: RecordType, record_id: str, *, limit: int = 20
) -> list[dict[str, Any]]:
    """The latest changes of one record, newest first."""
    log = kind.change_model
    statement = (
        select(log.id, log.kind, log.reactivated, log.diff, log.created_at)
        .where(log.record_id == record_id)
        .order_by(log.created_at.desc(), log.id.desc())
        .limit(limit)
    )
    async with db.read() as s:
        return [dict(row) for row in (await s.execute(statement)).mappings()]
