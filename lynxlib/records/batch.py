"""Set-based sync of many sites' records at once, for apps that read hundreds of sites in a run.

The outcome is that of `sync.sync` for each site, in a handful of statements for all of them, and
rows that did not change are not written.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Integer,
    Text,
    and_,
    any_,
    bindparam,
    case,
    func,
    literal,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.ext.asyncio import AsyncSession

from lynxlib.core.log import get_logger
from lynxlib.db.batch import given_rows
from lynxlib.records.record import RecordType, changed_fields, lock_table
from lynxlib.records.settings import RecordSettings
from lynxlib.records.sync import SyncResult

log = get_logger("records")


@dataclass
class SiteRecords:
    """What one site lists now: `ReadRecords.rows`, the column values by id."""

    site_id: int
    rows: Mapping[str, Mapping[str, Any]]
    # False if records may be missing: a partial listing, or `ReadRecords.all_read` is False.
    # Then none of the site's stored records counts as missed.
    complete: bool = True


async def _changed(
    s: AsyncSession, kind: RecordType, rows: Mapping[str, tuple[int, Mapping[str, Any]]]
) -> list[dict[str, Any]]:
    """The records that are new, inactive or different, with their stored `content_fields`."""
    table = kind.table
    compared = ("id", "content_hash", *kind.keep_known)
    new = given_rows(
        [table.c[c] for c in compared],
        [{c: values[c] for c in compared} for _, values in rows.values()],
    )
    differs = [
        and_(new.c[c].is_not(None), table.c[c].is_distinct_from(new.c[c])) for c in kind.keep_known
    ]
    query = (
        select(
            new.c.id.label("given_id"),
            table.c.is_active,  # NULL: not stored yet
            *(table.c[c] for c in dict.fromkeys((*kind.content_fields, *kind.keep_known))),
        )
        .select_from(new.outerjoin(table, table.c.id == new.c.id))
        .where(
            or_(
                table.c.id.is_(None),
                ~table.c.is_active,
                table.c.content_hash != new.c.content_hash,
                *differs,
            )
        )
    )
    return [dict(row) for row in (await s.execute(query)).mappings()]


async def _write(
    s: AsyncSession, kind: RecordType, rows: list[dict[str, Any]], now: datetime
) -> None:
    """Insert or overwrite the rows, which are there and active from now on."""
    table = kind.table
    given = [table.c[c] for c in rows[0]]
    new = given_rows(given, rows)
    stamp = literal(now, table.c.updated_at.type)
    names = [*(c.name for c in given), "first_seen_at", "last_seen_at", "updated_at"]
    # In the order of the ids, so that it cannot deadlock with another ordered update.
    source = select(*(new.c[c.name] for c in given), stamp, stamp, stamp).order_by(new.c.id)
    statement = insert(table).from_select(names, source)
    excluded = statement.excluded
    set_: dict[str, Any] = {c: excluded[c] for c in names if c not in ("id", "first_seen_at")}
    set_ |= {c: func.coalesce(table.c[c], excluded[c]) for c in kind.fill_once}
    set_ |= {c: func.coalesce(excluded[c], table.c[c]) for c in kind.keep_known}
    set_ |= {"is_active": True, "miss_count": 0, "removed_at": None}
    await s.execute(statement.on_conflict_do_update(index_elements=[table.c.id], set_=set_))


async def _count_misses(
    s: AsyncSession,
    kind: RecordType,
    seen: list[str],
    whole: list[int],
    now: datetime,
    limit: int,
) -> list[tuple[int, str]]:
    """Forget the misses of the records seen, and count one for the others of the `whole` sites;
    (site id, record id) of those now removed."""
    table = kind.table
    # As a subquery: Postgres hashes it whatever its version, where a long array may be searched
    # from the start for every row.
    seen_ids = select(func.unnest(bindparam(None, seen, type_=ARRAY(Text))))
    stamp = literal(now, table.c.updated_at.type)
    misses = table.c.miss_count + 1
    removed = misses >= limit
    # Two disjoint sets of rows, so one statement can do both.
    back = (
        update(table)
        .where(table.c.is_active, table.c.miss_count > 0, table.c.id.in_(seen_ids))
        .values(miss_count=0, last_seen_at=stamp)
        .cte("back")
    )
    gone = (
        update(table)
        .where(
            table.c.site_id == any_(bindparam(None, whole, type_=ARRAY(Integer))),
            table.c.is_active,
            table.c.id.not_in(seen_ids),
        )
        .values(
            miss_count=misses,
            is_active=~removed,
            removed_at=case((removed, stamp)),
            updated_at=case((removed, stamp), else_=table.c.updated_at),
        )
        .returning(table.c.site_id, table.c.id, table.c.is_active)
        .cte("gone")
    )
    query = select(gone.c.site_id, gone.c.id).where(~gone.c.is_active).add_cte(back)
    return [(site_id, rid) for site_id, rid in await s.execute(query)]


async def _log_changes(
    s: AsyncSession, kind: RecordType, changes: list[dict[str, Any]], now: datetime
) -> None:
    table = kind.change_model.__table__  # type: ignore[attr-defined]
    columns = [table.c[c] for c in ("site_id", "record_id", "kind", "reactivated", "diff")]
    new = given_rows(columns, changes)
    source = select(*(new.c[c.name] for c in columns), literal(now, table.c.created_at.type))
    names = [*(c.name for c in columns), "created_at"]
    await s.execute(insert(table).from_select(names, source))


async def sync_many(
    s: AsyncSession,
    kind: RecordType,
    sites: Sequence[SiteRecords],
    *,
    now: datetime,
    settings: RecordSettings,
    before_write: Callable[[AsyncSession, list[str]], Awaitable[None]] | None = None,
) -> dict[int, SyncResult]:
    """Store what the sites list now, each site once, and log the changes; the counts by site id.

    It runs in the caller's transaction, so that what the app keeps beside the records changes
    with them. It holds the table's lock from its first statement: read and judge the records
    before. `before_write` gets the ids about to be written, for rows they refer to.

    Otherwise than after `sync`: the counts of records that were left out are in the
    `ReadRecords`; `last_seen_at` moves only when a row is written, `updated_at`
    also when a record is removed; the change log names no run; the sites' own rows are left to
    `registry.batch.finish_sites`; and `embed_ids` stays empty (use `backfill_embeddings`).
    A record that two of the sites list belongs to the first.
    """
    results = {site.site_id: SyncResult(valid=len(site.rows)) for site in sites}
    if len(results) != len(sites):
        raise ValueError("a site is given twice")
    rows: dict[str, tuple[int, Mapping[str, Any]]] = {}
    for site in sites:
        for rid, values in site.rows.items():
            rows.setdefault(rid, (site.site_id, values))
    whole = [site.site_id for site in sites if site.complete]
    if not rows and not whole:
        return results
    # One at a time, `sync` included: two must not both find the same record new.
    await lock_table(s, kind.table)

    changes: list[dict[str, Any]] = []

    def note(change: str, site_id: int, rid: str, *, back: bool = False, diff: Any = None) -> None:
        entry = {"site_id": site_id, "record_id": rid, "kind": change}
        changes.append({**entry, "reactivated": back, "diff": diff or {}})
        results[site_id].changes.append((change, rid))

    written = await _changed(s, kind, rows) if rows else []
    for old in written:
        rid = old["given_id"]
        site_id, values = rows[rid]
        res = results[site_id]
        if not old["is_active"]:
            back = old["is_active"] is not None
            res.added += 1
            res.reactivated += back
            note("added", site_id, rid, back=back)
        elif diff := changed_fields(kind, old, values, settings.diff_text_max):
            res.updated += 1
            note("updated", site_id, rid, diff=diff)
    for site in sites:
        res = results[site.site_id]
        res.unchanged = len(site.rows) - res.added - res.updated

    if written:
        ids = [old["given_id"] for old in written]
        if before_write:
            await before_write(s, ids)
        await _write(s, kind, [{**rows[i][1], "site_id": rows[i][0]} for i in ids], now)
    limit = settings.scrape_misses_to_remove
    for site_id, rid in await _count_misses(s, kind, list(rows), whole, now, limit):
        results[site_id].removed += 1
        note("removed", site_id, rid)
    if changes:
        await _log_changes(s, kind, changes, now)
    log.info(
        "records.batch_synced",
        "Sites synced",
        table=kind.table.name,
        sites=len(sites),
        added=sum(r.added for r in results.values()),
        updated=sum(r.updated for r in results.values()),
        removed=sum(r.removed for r in results.values()),
        unchanged=sum(r.unchanged for r in results.values()),
    )
    return results
