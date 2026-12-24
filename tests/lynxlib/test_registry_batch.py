"""Many sites at a time: claiming, closing, disabling and flagging them; and script versions."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence
from datetime import timedelta
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import Select, delete, select

from lynxlib.core.clock import FixedClock
from lynxlib.core.errors import UsageError
from lynxlib.db import Database, DbSettings
from lynxlib.registry.batch import SiteOutcome, claim_sites, finish_sites
from lynxlib.registry.models import Site
from lynxlib.registry.service import SiteEntry, apply_entries, disable_missing
from lynxlib.review.service import list_open_items, open_reviews, resolve_reviews
from lynxlib.scripts.models import ScraperVersion
from lynxlib.scripts.versions import activate_version, add_version, list_versions

HOUR = timedelta(hours=1)
ALL = select(Site.id)


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock()


async def add_sites(db: Database, *slugs: str, **kw: Any) -> list[int]:
    async with db.session() as s, s.begin():
        values = {"status": "active", **kw}
        sites = [Site(slug=n, name=n, url=f"https://{n}.com", **values) for n in slugs]
        s.add_all(sites)
        await s.flush()
        return [site.id for site in sites]


async def by_slug(db: Database) -> dict[str, Site]:
    async with db.read() as s:
        return {site.slug: site for site in await s.scalars(select(Site))}


async def claim(
    db: Database,
    clock: FixedClock,
    size: int = 10,
    *,
    among: Select[tuple[int]] = ALL,
    slugs: Sequence[str] = (),
) -> list[str]:
    async with db.session() as s, s.begin():
        sites = await claim_sites(
            s, now=clock.now(), lease=3 * HOUR, size=size, among=among, slugs=slugs
        )
        return [site.slug for site in sites]


# --- claiming -------------------------------------------------------------------------------------


async def test_due_sites_are_claimed_once_the_biggest_first(
    db: Database, clock: FixedClock
) -> None:
    await add_sites(db, "new")
    await add_sites(db, "empty", last_good_count=0)
    await add_sites(db, "small", last_good_count=3, next_run_at=clock.now())
    await add_sites(db, "big", last_good_count=90, next_run_at=clock.now() - HOUR)
    await add_sites(db, "later", last_good_count=999, next_run_at=clock.now() + HOUR)
    await add_sites(db, "off", status="disabled")
    assert await claim(db, clock, 2) == ["big", "small"]
    assert await claim(db, clock) == ["empty", "new"]
    assert await claim(db, clock) == []
    clock.advance(hours=3)  # a run that died never closed them
    assert sorted(await claim(db, clock)) == ["big", "empty", "later", "new", "small"]


async def test_named_sites_are_claimed_whether_due_or_not(db: Database, clock: FixedClock) -> None:
    await add_sites(db, "a", "b", next_run_at=clock.now() + HOUR)
    await add_sites(db, "off", status="disabled")
    assert await claim(db, clock, slugs=["b", "off", "unknown"]) == ["b"]


async def test_only_the_apps_own_sites_are_claimed(db: Database, clock: FixedClock) -> None:
    mine, _ = await add_sites(db, "mine", "other")
    assert await claim(db, clock, among=ALL.where(Site.id == mine)) == ["mine"]


async def test_two_runs_at_once_do_not_share_a_site(
    engine: object, db_url: str, clock: FixedClock
) -> None:
    db = Database.from_settings(DbSettings(_env_file=None), url=db_url)
    names = [f"t{uuid.uuid4().hex}" for _ in range(2)]
    ids = await add_sites(db, *names)
    among = ALL.where(Site.id.in_(ids))
    try:
        async with db.session() as first, first.begin():
            (held,) = await claim_sites(first, now=clock.now(), lease=HOUR, size=1, among=among)
            async with asyncio.timeout(10):  # it does not wait for the first one
                other = await claim(db, clock, among=among)
        assert sorted([held.slug, *other]) == sorted(names)
    finally:
        async with db.session() as s, s.begin():
            await s.execute(delete(Site).where(Site.id.in_(ids)))
        await db.dispose()


async def test_finishing_sites(db: Database, clock: FixedClock) -> None:
    a, b, _ = await add_sites(db, "a", "b", "c", last_good_count=5)
    now = clock.now()
    async with db.session() as s, s.begin():
        await finish_sites(s, [])
        await finish_sites(
            s, [SiteOutcome(a, now, now + 24 * HOUR, 0), SiteOutcome(b, now, now + HOUR)]
        )
    sites = await by_slug(db)
    assert [(sites[n].last_good_count, sites[n].last_run_at) for n in "abc"] == [
        (0, now),
        (5, now),
        (5, None),
    ]
    assert (sites["a"].next_run_at, sites["b"].next_run_at) == (now + 24 * HOUR, now + HOUR)


# --- the list of sites ----------------------------------------------------------------------------


def test_a_key_is_the_slug() -> None:
    entry = SiteEntry(name="Acme, Inc.", url="https://acme.com", key="acme-west")
    assert entry.slug == "acme-west"
    for bad in ("Acme", "a b", "a-", ""):
        with pytest.raises(ValidationError):
            SiteEntry(name="Acme", url="https://acme.com", key=bad)


async def test_entries_can_start_as_active(db: Database, clock: FixedClock) -> None:
    def entry(url: str) -> SiteEntry:
        return SiteEntry(name="Acme", url=url)

    async def apply(url: str) -> tuple[str, ...]:
        async with db.session() as s, s.begin():
            (done,) = await apply_entries(
                s, [entry(url)], default_interval=24, now=clock.now(), new_status="active"
            )
            return done.changes

    await apply("https://acme.com")
    assert (await by_slug(db))["acme"].status == "active"
    assert await apply("https://acme.org") == ("url: 'https://acme.com' -> 'https://acme.org'",)
    assert (await by_slug(db))["acme"].status == "active"


async def test_many_sites_are_added_at_once(db: Database, clock: FixedClock) -> None:
    # More values than one statement has parameters for.
    entries = [SiteEntry(name=f"Site {n}", url="https://x.com") for n in range(5000)]
    async with db.session() as s, s.begin():
        rows = await apply_entries(s, entries, default_interval=24, now=clock.now())
    assert len(rows) == len(await by_slug(db)) == 5000


async def test_sites_that_left_the_list_are_disabled(db: Database, clock: FixedClock) -> None:
    ids = await add_sites(db, "kept", "left")
    await add_sites(db, "pending", status="pending")
    await add_sites(db, "other")
    async with db.session() as s, s.begin():
        own = ALL.where(Site.id.in_(ids))
        assert await disable_missing(s, ["kept"], among=own, now=clock.now()) == [ids[1]]
        assert await disable_missing(s, ["kept"], among=own, now=clock.now()) == []
        with pytest.raises(UsageError):
            await disable_missing(s, [], among=own, now=clock.now())
    states = {slug: site.status for slug, site in (await by_slug(db)).items()}
    assert states == {
        "kept": "active",
        "left": "disabled",
        "pending": "pending",
        "other": "active",
    }


async def test_many_review_items_are_opened_at_once(db: Database, clock: FixedClock) -> None:
    a, b = await add_sites(db, "a", "b")
    async with db.session() as s, s.begin():
        assert await open_reviews(s, [], clock.now()) == {}
        first = await open_reviews(s, [(a, "unreadable", "no list")], clock.now())
        later = clock.advance(hours=1)
        again = await open_reviews(s, [(a, "blocked", None), (b, "unreadable", "x")], later)
    assert again[a] == first[a]
    items = {i.site: (i.reason, i.detail, i.occurrences) for i in await list_open_items(db)}
    assert items == {"a": ("blocked", None, 2), "b": ("unreadable", "x", 1)}
    assert (await by_slug(db))["a"].status == "active"
    async with db.session() as s, s.begin():
        assert await resolve_reviews(s, [a], now=later, by="me", note="read again") == [a]
        assert await resolve_reviews(s, [a], now=later, by="me") == []
    assert [i.site for i in await list_open_items(db)] == ["b"]


# --- script versions ------------------------------------------------------------------------------


async def test_a_stored_version_waits_to_be_accepted(db: Database, clock: FixedClock) -> None:
    await add_sites(db, "acme")

    async def add(source: str) -> int:
        return await add_version(
            db,
            "acme",
            source,
            strategy="html",
            origin="hand",
            allowed_domains=["acme.com"],
            report={"records": 3},
            now=clock.now(),
        )

    assert await add("a = 1") == 1
    await activate_version(db, "acme", 1, by="me", now=clock.now())
    assert await add("a = 2") == 2
    versions = await list_versions(db, "acme")
    assert [(v.version, v.status, v.validation) for v in versions] == [
        (2, "candidate", "records=3"),
        (1, "accepted", "records=3"),
    ]
    async with db.read() as s:
        stored = await s.scalar(select(ScraperVersion).where(ScraperVersion.version == 2))
    assert stored is not None
    assert (stored.source, stored.allowed_domains, len(stored.file_hash or "")) == (
        "a = 2",
        ["acme.com"],
        64,
    )
