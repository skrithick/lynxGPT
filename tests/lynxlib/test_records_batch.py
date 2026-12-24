"""Syncing many sites at once, against a real Postgres, and next to `sync`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest
from example import LISTINGS, Listing, ListingChange, normalize
from sqlalchemy import event, func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from lynxlib.core.clock import FixedClock
from lynxlib.db import Database
from lynxlib.records.batch import SiteRecords, sync_many
from lynxlib.records.changes import recent_changes, record_changes
from lynxlib.records.record import RecordType, read_records
from lynxlib.records.settings import RecordSettings
from lynxlib.records.sync import SyncResult, sync
from lynxlib.registry.models import Site

SETTINGS = RecordSettings(_env_file=None, scrape_misses_to_remove=2)


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock()


def rec(i: int, host: str = "x", **kw: Any) -> dict[str, Any]:
    return {"title": f"Item {i}", "url": f"https://{host}.com/{i}", "location": "Berlin", **kw}


async def make_site(db: Database, slug: str = "acme") -> int:
    async with db.session() as s, s.begin():
        site = Site(slug=slug, name="Acme", url="https://x.com/items", status="active")
        s.add(site)
        await s.flush()
        return site.id


def listed(
    site_id: int,
    raw: Sequence[object],
    now: datetime,
    *,
    kind: RecordType = LISTINGS,
    complete: bool = True,
) -> SiteRecords:
    defaults = {"name": "Acme", "slug": "acme", "url": "https://x.com/items"}
    read = read_records(kind, raw, defaults, now)
    return SiteRecords(site_id, read.rows, complete and read.all_read)


async def save(
    db: Database, sites: Sequence[SiteRecords], now: datetime, kind: RecordType = LISTINGS
) -> dict[int, SyncResult]:
    async with db.session() as s, s.begin():
        return await sync_many(s, kind, sites, now=now, settings=SETTINGS)


async def one(db: Database, site_id: int, raw: Sequence[object], now: datetime, **kw: Any) -> Any:
    kind = kw.get("kind", LISTINGS)
    return (await save(db, [listed(site_id, raw, now, **kw)], now, kind))[site_id]


async def row(db: Database, i: int, host: str = "x") -> Listing:
    async with db.read() as s:
        query = select(Listing).where(Listing.url == f"https://{host}.com/{i}")
        return (await s.execute(query)).scalar_one()


async def logged(db: Database) -> list[ListingChange]:
    async with db.read() as s:
        return list(await s.scalars(select(ListingChange).order_by(ListingChange.id)))


# --- the same outcome as `sync` -------------------------------------------------------------------

# One scrape after another.
SCRAPES: list[list[Any]] = [
    [rec(1), rec(2, description="d", skills=["Go"]), rec(3, salary_text="$100,000 a year")],
    [rec(1), rec(2, description="d", skills=["go"]), rec(3, salary_text="$100,000 a year")],
    [rec(1, location="Paris"), rec(2, description="e" * 500), rec(4, posted_date="2026-01-02")],
    [rec(1, location="Paris"), rec(3, salary_text="$120,000 a year"), rec(4)],
    [rec(1, location="Paris", team="core"), "junk", {"url": "https://x.com/9"}, rec(5), rec(5)],
    [rec(5)],
    [rec(1), rec(2), rec(3), rec(4, posted_date="2026-01-09"), rec(5)],
    [],
    [],
    [rec(2, title='It’s “new” \\ " \n né 日本 \x00', team={"a": [1, 2.5, None, True]})],
]


async def _state(db: Database, site_id: int) -> tuple[list[Any], list[Any]]:
    skipped = {"id", "site_id", "url", "content_hash", "embedding", "search_vector"}
    # The two differ by intent: see the docstring of `sync_many`.
    skipped |= {"last_seen_at", "updated_at"}
    async with db.read() as s:
        rows = list(await s.scalars(select(Listing).where(Listing.site_id == site_id)))
        log = list(
            await s.execute(
                select(ListingChange, Listing.url)
                .join(Listing, Listing.id == ListingChange.record_id)
                .where(ListingChange.site_id == site_id)
            )
        )
    columns = [c.name for c in Listing.__table__.columns if c.name not in skipped]
    records = [(r.url.rpartition("/")[2], [getattr(r, c) for c in columns]) for r in rows]
    changes = [
        (c.created_at, url.rpartition("/")[2], c.kind, c.reactivated, c.diff, c.scrape_run_id)
        for c, url in log
    ]
    return sorted(records, key=lambda r: r[0]), sorted(changes, key=lambda c: c[:3])


async def test_it_comes_to_the_same_as_sync(db: Database, clock: FixedClock) -> None:
    single, batched = await make_site(db, "single"), await make_site(db, "batched")

    def at(host: str, raw: list[Any]) -> list[Any]:
        return [
            {**r, "url": r["url"].replace("//x", f"//{host}")} if isinstance(r, dict) else r
            for r in raw
        ]

    for raw in SCRAPES:
        now = clock.advance(hours=24)
        a = await sync(db, LISTINGS, single, at("a", raw), now=now, settings=SETTINGS)
        b = await one(db, batched, at("b", raw), now)
        for count in ("added", "updated", "removed", "reactivated"):
            assert getattr(a, count) == getattr(b, count), (count, raw)
        assert sorted(k for k, _ in a.changes) == sorted(k for k, _ in b.changes)
        assert await _state(db, single) == await _state(db, batched), raw
    kinds = {(c.kind, c.reactivated) for c in await logged(db)}
    assert kinds == {("added", False), ("added", True), ("updated", False), ("removed", False)}


# --- each case ------------------------------------------------------------------------------------


async def test_new_records_of_many_sites_are_counted_per_site(
    db: Database, clock: FixedClock
) -> None:
    a, b, c = [await make_site(db, slug) for slug in "abc"]
    now = clock.now()
    sites = [listed(a, [rec(1), rec(2)], now), listed(b, [rec(3)], now), listed(c, [], now)]
    done = await save(db, sites, now)
    assert [(done[i].added, done[i].unchanged, done[i].valid) for i in (a, b, c)] == [
        (2, 0, 2),
        (1, 0, 1),
        (0, 0, 0),
    ]
    stored = await row(db, 1)
    assert (stored.site_id, stored.is_active, stored.miss_count) == (a, True, 0)
    assert stored.first_seen_at == stored.last_seen_at == stored.updated_at == now
    assert done[b].changes == [("added", (await row(db, 3)).id)]


async def _places(db: Database) -> dict[str, str]:
    """Where each row lies, which moves with every write of it, whether or not a value differs."""
    async with db.read() as s:
        found = await s.execute(text("SELECT url, ctid::text AS place FROM listings"))
        return {row.url: row.place for row in found}


async def test_unchanged_rows_are_not_written(db: Database, clock: FixedClock) -> None:
    sid = await make_site(db)
    raw = [rec(1, skills=["Go", "SQL"], posted_date="2026-01-02"), rec(2)]
    await one(db, sid, raw, clock.now())
    before = await _places(db)
    again = await one(db, sid, raw, clock.advance(hours=24))
    assert (again.added, again.updated, again.removed, again.unchanged) == (0, 0, 0, 2)
    assert await _places(db) == before
    await one(db, sid, [raw[0], rec(2, location="Paris")], clock.advance(hours=24))
    after = await _places(db)
    assert [url for url in before if before[url] != after[url]] == ["https://x.com/2"]


async def test_a_change_is_logged_with_its_diff(db: Database, clock: FixedClock) -> None:
    sid = await make_site(db)
    await one(db, sid, [rec(1)], clock.now())
    later = clock.advance(hours=24)
    done = await one(db, sid, [rec(1, location="Paris")], later)
    entry = (await logged(db))[-1]
    assert (entry.kind, entry.diff) == ("updated", {"location": {"old": "Berlin", "new": "Paris"}})
    assert (entry.created_at, entry.site_id) == (later, sid)
    stored = await row(db, 1)
    assert done.changes == [("updated", stored.id)]
    assert (stored.updated_at, stored.first_seen_at) == (later, later - timedelta(hours=24))


async def test_a_record_back_after_a_miss_starts_anew(db: Database, clock: FixedClock) -> None:
    sid = await make_site(db)
    for raw, misses in (([rec(1), rec(2)], 0), ([rec(2)], 1), ([rec(1), rec(2)], 0)):
        done = await one(db, sid, raw, clock.advance(hours=24))
        assert (await row(db, 1)).miss_count == misses
    assert (done.added, done.unchanged) == (0, 2)
    assert len(await logged(db)) == 2


async def test_a_record_is_removed_at_the_limit_and_can_return(
    db: Database, clock: FixedClock
) -> None:
    sid = await make_site(db)
    await one(db, sid, [rec(1), rec(2)], clock.now())
    first = await one(db, sid, [rec(2)], clock.advance(hours=24))
    second = await one(db, sid, [rec(2)], clock.advance(hours=24))
    gone = await row(db, 1)
    assert (first.removed, second.removed) == (0, 1)
    assert (gone.is_active, gone.removed_at, gone.updated_at) == (False, clock.now(), clock.now())
    assert second.changes == [("removed", gone.id)]
    assert (await one(db, sid, [rec(2)], clock.advance(hours=24))).removed == 0  # already
    back = await one(db, sid, [rec(1), rec(2)], clock.advance(hours=24))
    stored = await row(db, 1)
    assert (back.added, back.reactivated) == (1, 1)
    assert (stored.is_active, stored.miss_count, stored.removed_at) == (True, 0, None)
    assert stored.first_seen_at < clock.now()
    assert [(c.kind, c.reactivated) for c in await logged(db)][-2:] == [
        ("removed", False),
        ("added", True),
    ]


async def test_a_partial_listing_removes_nothing(db: Database, clock: FixedClock) -> None:
    sid, other = await make_site(db), await make_site(db, "other")
    now = clock.now()
    await save(db, [listed(sid, [rec(1), rec(2)], now), listed(other, [rec(3)], now)], now)
    for _ in range(3):
        now = clock.advance(hours=24)
        some = listed(sid, [rec(2, location="Paris"), rec(4)], now, complete=False)
        await save(db, [some, listed(other, [], now)], now)
    assert ((await row(db, 1)).miss_count, (await row(db, 4)).is_active) == (0, True)
    assert not (await row(db, 3)).is_active  # the other site's listing was whole


async def test_a_record_listed_by_two_sites_belongs_to_the_first(
    db: Database, clock: FixedClock
) -> None:
    a, b = await make_site(db, "a"), await make_site(db, "b")
    for expected in ((1, 0), (0, 0), (0, 0)):
        now = clock.advance(hours=24)
        done = await save(db, [listed(a, [rec(1)], now), listed(b, [rec(1)], now)], now)
        assert (done[a].added, done[b].added) == expected
    # Only the second site still lists it: it is not missing.
    for _ in range(3):
        now = clock.advance(hours=24)
        done = await save(db, [listed(a, [], now), listed(b, [rec(1)], now)], now)
        assert (done[a].removed, done[b].unchanged) == (0, 1)
    stored = await row(db, 1)
    assert (stored.site_id, stored.is_active, stored.miss_count) == (a, True, 0)
    assert [c.kind for c in await logged(db)] == ["added"]


async def test_a_site_is_given_once(db: Database, clock: FixedClock) -> None:
    with pytest.raises(ValueError, match="twice"):
        await save(db, [SiteRecords(1, {}), SiteRecords(1, {})], clock.now())


async def test_a_failed_read_changes_nothing(db: Database, clock: FixedClock) -> None:
    sid = await make_site(db)
    await one(db, sid, [rec(1)], clock.now())
    for _ in range(3):
        done = await one(db, sid, [], clock.advance(hours=24), complete=False)
        assert done == SyncResult()
    assert (await row(db, 1)).miss_count == 0


# --- keep_known -----------------------------------------------------------------------------------


def _with_country(
    raw: Mapping[str, Any], defaults: Mapping[str, str], now: datetime
) -> dict[str, Any]:
    rest = {k: v for k, v in raw.items() if k != "country"}
    return {**normalize(rest, defaults, now), "country": raw.get("country")}


KEEPING = replace(
    LISTINGS,
    normalize=_with_country,
    keep_known=("country",),
    content_fields=(*LISTINGS.content_fields, "country"),
)


@pytest.mark.parametrize("batched", [True, False])
async def test_a_known_value_is_kept_until_another_comes(
    db: Database, clock: FixedClock, batched: bool
) -> None:
    sid = await make_site(db)

    async def scrape(**kw: Any) -> tuple[int, str | None]:
        now = clock.advance(hours=24)
        if batched:
            done = await one(db, sid, [rec(1, **kw)], now, kind=KEEPING)
        else:
            done = await sync(db, KEEPING, sid, [rec(1, **kw)], now=now, settings=SETTINGS)
        return done.updated, (await row(db, 1)).country

    assert await scrape() == (0, None)
    assert await scrape(country="DE") == (1, "DE")  # with the same content hash
    assert await scrape() == (0, "DE")
    assert await scrape(location="Paris") == (1, "DE")  # written, but the value is not known
    assert (await logged(db))[-1].diff == {"location": {"old": "Berlin", "new": "Paris"}}
    assert await scrape(location="Paris", country="FR") == (1, "FR")
    assert (await logged(db))[-1].diff == {"country": {"old": "DE", "new": "FR"}}


async def test_an_opaque_column_is_logged_without_its_values(
    db: Database, clock: FixedClock
) -> None:
    sid = await make_site(db)
    kind = replace(KEEPING, opaque={"country": "origin"})
    for raw in (rec(1), rec(1, country="DE"), rec(1, country="FR", location="Paris")):
        await one(db, sid, [raw], clock.advance(hours=24), kind=kind)
    first, second = [c.diff for c in await logged(db)][1:]
    assert first == {"origin": {"changed": True}}
    assert second == {**first, "location": {"old": "Berlin", "new": "Paris"}}
    with pytest.raises(ValueError, match="not in content_fields: extra"):
        replace(LISTINGS, opaque={"extra": "x"})


def test_a_column_is_not_both_kept_and_filled_once() -> None:
    with pytest.raises(ValueError, match="in both keep_known and fill_once: posted_at"):
        replace(LISTINGS, keep_known=("posted_at",))
    with pytest.raises(ValueError, match="keep_known: listings has no column nope"):
        replace(LISTINGS, keep_known=("nope",))


# --- before_write ---------------------------------------------------------------------------------


async def test_before_write_sees_only_what_is_about_to_be_written(
    db: Database, clock: FixedClock
) -> None:
    sid = await make_site(db)
    calls: list[tuple[int, int]] = []

    async def before(s: AsyncSession, ids: list[str]) -> None:
        stored = select(func.count()).select_from(Listing)
        calls.append((len(ids), int(await s.scalar(stored) or 0)))

    async def scrape(raw: list[Any]) -> None:
        now = clock.advance(hours=24)
        async with db.session() as s, s.begin():
            sites = [listed(sid, raw, now)]
            await sync_many(s, LISTINGS, sites, now=now, settings=SETTINGS, before_write=before)

    await scrape([rec(1), rec(2)])
    await scrape([rec(1), rec(2)])
    await scrape([rec(1), rec(2, location="Paris"), rec(3)])
    assert calls == [(2, 0), (2, 2)]


# --- cost -----------------------------------------------------------------------------------------


async def test_the_number_of_statements_is_constant(
    db: Database, engine: AsyncEngine, clock: FixedClock
) -> None:
    counts = []
    for sites, records in ((1, 5), (8, 60)):
        ids = [await make_site(db, f"s{sites}-{n}") for n in range(sites)]
        seen: list[str] = []

        def note(_c: Any, _cur: Any, sql: str, *_: Any, seen: list[str] = seen) -> None:
            if not sql.startswith(("SAVEPOINT", "RELEASE")):
                seen.append(sql)

        event.listen(engine.sync_engine, "before_cursor_execute", note)
        try:
            for place in ("Berlin", "Paris"):
                now = clock.advance(hours=24)
                batch = [
                    listed(i, [rec(n, f"h{i}", location=place) for n in range(records)], now)
                    for i in ids
                ]
                await save(db, batch, now)
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", note)
        counts.append(len(seen))
    assert counts == [10, 10]  # five for each batch


# --- reading the log ------------------------------------------------------------------------------


async def test_the_log_is_read_with_the_record_type_alone(db: Database, clock: FixedClock) -> None:
    a, b = await make_site(db, "a"), await make_site(db, "b")
    start = clock.now()
    await save(db, [listed(a, [rec(1)], start), listed(b, [rec(2)], start)], start)
    later = clock.advance(hours=24)
    await one(db, a, [rec(1, location="Paris")], later)
    newest, *rest = await recent_changes(db, LISTINGS, columns=("title", "location"), limit=10)
    assert (newest["kind"], newest["title"], newest["location"], newest["site"]) == (
        "updated",
        "Item 1",
        "Paris",
        "a",
    )
    assert newest["record_id"] == (await row(db, 1)).id
    assert len(rest) == 2

    async def count(**kw: Any) -> int:
        return len(await recent_changes(db, LISTINGS, columns=(), **{"limit": 10, **kw}))

    assert [
        await count(change="added"),
        await count(change="added", site="b"),
        await count(since=later),
        await count(limit=1),
    ] == [2, 1, 1, 1]
    entries = await record_changes(db, LISTINGS, newest["record_id"])
    assert [e["kind"] for e in entries] == ["updated", "added"]
    assert await record_changes(db, LISTINGS, "nope") == []
