"""Set-based sync of one site's scraped records into the app's table and change log."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Text, any_, bindparam, case, func, literal, select, update
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.ext.asyncio import AsyncSession

from lynxlib.core.errors import NotFound
from lynxlib.core.log import get_logger
from lynxlib.db import Database
from lynxlib.records.record import (
    InvalidRecord,
    RecordType,
    RecordTypeError,
    diff_values,
    embed_hash_of,
    embeddable,
    lock_table,
    normalized,
)
from lynxlib.records.settings import RecordSettings
from lynxlib.registry.models import Site

log = get_logger("records")


@dataclass
class SyncResult:
    added: int = 0
    updated: int = 0
    removed: int = 0
    reactivated: int = 0  # of those added
    unchanged: int = 0
    invalid: int = 0
    valid: int = 0  # includes what `out_of_scope` left out
    invalid_reasons: dict[str, int] = field(default_factory=dict)
    out_of_scope: dict[str, int] = field(default_factory=dict)
    # Written rows that are new, have no vector or have new text to embed.
    embed_ids: list[str] = field(default_factory=list)
    changes: list[tuple[str, str]] = field(default_factory=list)  # (kind, record id)


def _any(ids: Sequence[str]) -> Any:
    """`= ANY(:ids)`: one parameter however many ids there are."""
    return any_(bindparam("ids", list(ids), type_=ARRAY(Text), unique=True))


def _read_records(
    kind: RecordType,
    records: Sequence[object],
    defaults: Mapping[str, str],
    now: datetime,
    res: SyncResult,
) -> tuple[dict[str, dict[str, Any]], bool]:
    """The values to store by id, counting in `res` what is left out; and whether every record
    could be read, so that those not among them are known to be missing."""
    found: dict[str, dict[str, Any]] = {}
    errors: list[Exception] = []
    for raw in records:
        try:
            values = normalized(kind, raw, defaults, now)
            why = kind.in_scope(values) if kind.in_scope else None
        except RecordTypeError:
            raise
        except Exception as exc:  # one odd record must not fail the others
            if isinstance(exc, InvalidRecord):
                reason = exc.reason
            else:
                reason = "normalize_error"
                errors.append(exc)
            res.invalid += 1
            res.invalid_reasons[reason] = res.invalid_reasons.get(reason, 0) + 1
            continue
        res.valid += 1
        if why:
            res.out_of_scope[why] = res.out_of_scope.get(why, 0) + 1
        else:
            found.setdefault(values["id"], values)
    if errors:
        # With nothing left this is a fault in the record type.
        if not res.valid:
            raise errors[0]
        log.warning(
            "records.normalize_failed",
            "Records could not be read, so nothing is counted as missing",
            count=len(errors),
            error=repr(errors[0]),
        )
    return found, not errors


async def _count_misses(
    s: AsyncSession, kind: RecordType, site_id: int, seen: list[str], now: datetime, limit: int
) -> list[str]:
    """Count a miss for the site's active rows not seen; return the ids now removed."""
    table = kind.table
    misses = table.c.miss_count + 1
    gone = await s.execute(
        update(table)
        .where(table.c.site_id == site_id, table.c.is_active, ~(table.c.id == _any(seen)))
        .values(
            miss_count=misses,
            is_active=misses < limit,
            removed_at=case((misses >= limit, literal(now, table.c.removed_at.type))),
        )
        .returning(table.c.id, table.c.is_active)
    )
    return [rid for rid, active in gone.all() if not active]


async def _upsert(
    s: AsyncSession, kind: RecordType, rows: list[dict[str, Any]], columns: Sequence[str]
) -> None:
    table = kind.table
    statement = insert(table)
    new = statement.excluded
    set_: dict[str, Any] = {c: new[c] for c in columns}
    for c in kind.fill_once:
        set_[c] = func.coalesce(table.c[c], new[c])
    await s.execute(statement.on_conflict_do_update(index_elements=[table.c.id], set_=set_), rows)


async def sync(
    db: Database,
    kind: RecordType,
    site_id: int,
    records: Sequence[object],
    *,
    now: datetime,
    settings: RecordSettings,
    run_id: int | None = None,
    within: Callable[[AsyncSession, SyncResult], AbstractAsyncContextManager[None]] | None = None,
) -> SyncResult:
    """Apply one scrape of a site to the database in a single transaction.

    A stored row that no record names is counted as missed, unless a record could not be read
    (`normalize_error`): it may have been that row's.

    `within` is entered inside the transaction before anything is written, and left after the
    last write, with the counts filled in; raising from it undoes the sync.
    """
    res = SyncResult()
    table = kind.table
    async with db.session() as s, s.begin(), within(s, res) if within else nullcontext():
        # Ids are global (a URL's hash): two sites listing the same URL must not classify it at
        # the same time, or both would record "added". Syncs are short, so they take turns.
        await lock_table(s, table)
        site = await s.scalar(select(Site).where(Site.id == site_id).with_for_update())
        if site is None:
            raise NotFound(f"site {site_id} not found")
        defaults = {"name": site.name, "slug": site.slug, "url": site.url}
        found, all_read = _read_records(kind, records, defaults, now, res)

        seen = list(found)
        stored = select(table.c.id, table.c.is_active, table.c.content_hash)
        existing = {r.id: r for r in await s.execute(stored.where(table.c.id == _any(seen)))}
        same: list[str] = []
        changed: list[str] = []
        write: list[str] = []
        changes: list[dict[str, Any]] = []

        def note(
            change: str, rid: str, *, reactivated: bool = False, diff: dict[str, Any] | None = None
        ) -> None:
            changes.append(
                {"kind": change, "record_id": rid, "reactivated": reactivated, "diff": diff or {}}
            )

        for rid, values in found.items():
            old = existing.get(rid)
            if old is None or not old.is_active:
                back = old is not None
                res.added += 1
                res.reactivated += back
                write.append(rid)
                note("added", rid, reactivated=back)
            elif old.content_hash == values["content_hash"]:
                same.append(rid)
            else:
                changed.append(rid)
                write.append(rid)
        res.unchanged = len(same)

        if changed:
            columns = [table.c[c] for c in ("id", *kind.content_fields)]
            query = select(*columns).where(table.c.id == _any(changed))
            for row in (await s.execute(query)).mappings().all():
                rid = row["id"]
                diff = diff_values(
                    kind.content_fields, dict(row), found[rid], settings.diff_text_max
                )
                if diff:
                    res.updated += 1
                    note("updated", rid, diff=diff)
                else:
                    res.unchanged += 1

        if write:
            lifecycle = {
                "site_id": site_id,
                "is_active": True,
                "miss_count": 0,
                "removed_at": None,
                "last_seen_at": now,
                "updated_at": now,
            }
            rows = [{**found[rid], **lifecycle, "first_seen_at": now} for rid in write]
            overwritten = [c for c in {**found[write[0]], **lifecycle} if c != "id"]
            await _upsert(s, kind, rows, overwritten)
            # Read back, so that the text is made from the row as it is now stored.
            query = embeddable(table).where(table.c.id == _any(write))
            stale = {
                r["id"]
                for r in (await s.execute(query)).mappings()
                if r["no_vector"] or r["embed_hash"] != embed_hash_of(kind.embed_text(dict(r)))
            }
            res.embed_ids = [rid for rid in write if rid in stale]
        if same:
            await s.execute(
                update(table).where(table.c.id == _any(same)).values(last_seen_at=now, miss_count=0)
            )

        if all_read:
            limit = settings.scrape_misses_to_remove
            for rid in await _count_misses(s, kind, site_id, seen, now, limit):
                res.removed += 1
                note("removed", rid)

        if changes:
            stamp = {"scrape_run_id": run_id, "site_id": site_id, "created_at": now}
            await s.execute(insert(kind.change_model), [{**c, **stamp} for c in changes])
        # Records that could not be read say nothing about how many the site has.
        floor = 0 if all_read else site.last_good_count or 0
        site.last_good_count = max(res.valid, floor)
        site.last_run_at = now
        site.next_run_at = now + timedelta(hours=site.scrape_interval_hours)
        site.unreachable_streak = 0
        site.updated_at = now
    res.changes = [(c["kind"], c["record_id"]) for c in changes]
    log.info(
        "records.synced",
        "Site synced",
        table=table.name,
        site_id=site_id,
        added=res.added,
        updated=res.updated,
        removed=res.removed,
        reactivated=res.reactivated,
        unchanged=res.unchanged,
        invalid=res.invalid,
        invalid_reasons=res.invalid_reasons,
        out_of_scope=res.out_of_scope,
    )
    return res
