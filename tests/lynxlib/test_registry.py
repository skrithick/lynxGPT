"""The site registry and the review queue."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, func, select, text

from lynxlib.core.clock import FixedClock
from lynxlib.core.errors import NotFound, UsageError
from lynxlib.db import Database, DbSettings
from lynxlib.deps import Settings
from lynxlib.registry.models import Site
from lynxlib.registry.service import (
    SiteEntry,
    find_site,
    list_sites,
    load_sites_file,
    slugify,
    sync_sites,
)
from lynxlib.registry.settings import RegistrySettings
from lynxlib.review.models import ReviewItem
from lynxlib.review.service import (
    list_open_items,
    mark_needs_review,
    open_review,
    resolve_item,
    resolve_review,
    void_site,
)

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock()


def write(tmp_path: Path, body: str, encoding: str = "utf-8") -> Path:
    path = tmp_path / "sites.yaml"
    path.write_text(body, encoding=encoding)
    return path


def entry(name: str, url: str | None = None, interval_hours: int | None = None) -> SiteEntry:
    url = url or f"https://{slugify(name)}.com/list"
    return SiteEntry(name=name, url=url, interval_hours=interval_hours)


async def add_site(db: Database, slug: str = "acme", status: str = "active") -> int:
    async with db.session() as s, s.begin():
        site = Site(slug=slug, name=slug, url=f"https://{slug}.com", status=status)
        s.add(site)
        await s.flush()
        return site.id


async def site(db: Database, slug: str = "acme") -> Site:
    async with db.read() as s:
        return await find_site(s, slug)


# --- the sites file -------------------------------------------------------------------------------


def test_slugify() -> None:
    assert slugify("Acme Robotics, Inc.") == "acme-robotics-inc"


def test_a_good_file_loads(tmp_path: Path) -> None:
    body = (
        "sites:\n  - {name: Acme, url: ' https://acme.com/list '}\n"
        "  - {name: Beta, url: 'http://beta.io', interval_hours: 6}\n"
    )
    entries = load_sites_file(write(tmp_path, body))
    assert [(e.slug, e.url, e.interval_hours) for e in entries] == [
        ("acme", "https://acme.com/list", None),
        ("beta", "http://beta.io", 6),
    ]


def test_a_byte_order_mark_is_accepted(tmp_path: Path) -> None:
    body = "sites:\n  - {name: Acme, url: 'https://acme.com'}\n"
    assert [e.slug for e in load_sites_file(write(tmp_path, body, "utf-8-sig"))] == ["acme"]


def test_an_empty_list_loads(tmp_path: Path) -> None:
    assert load_sites_file(write(tmp_path, "sites: []")) == []


@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        ("", "top-level 'sites:' list"),
        ("- {name: A, url: 'https://a.com'}", "top-level 'sites:' list"),
        ("sites: 3", "top-level 'sites:' list"),
        ("sites: [3]", "sites[0]: "),
        ("sites: [{name: A, url: ftp://x}]", "absolute http(s) URL"),
        ("sites: [{name: A, url: 'http://['}]", "sites[0].url"),
        ("sites: [{name: A, url: 'https://a.com'}, {name: a, url: 'https://b.com'}]", "duplicates"),
        ("sites: [{name: A, url: 'https://a.com', interval_hours: 0}]", "interval_hours"),
        ("sites: [{name: A, url: 'https://a.com', bogus: 1}]", "bogus"),
        ("sites: [{name: '!!', url: 'https://a.com'}]", "empty slug"),
        ("sites: [", "not valid YAML"),
        ("sites: !!python/object/apply:os.getcwd []", "not valid YAML"),
        ("sites: 2026-02-30", "not valid YAML"),
        ("sites: !!bool perhaps", "not valid YAML"),
        ("[" * 5000, "not valid YAML"),
    ],
)
def test_invalid_files_are_refused(tmp_path: Path, body: str, fragment: str) -> None:
    with pytest.raises(UsageError) as e:
        load_sites_file(write(tmp_path, body))
    assert fragment in e.value.message


def test_a_syntax_error_says_where_it_is(tmp_path: Path) -> None:
    body = "sites:\n  - name: Acme\n    url: 'https://acme.com'\n   bad: [\n"
    with pytest.raises(UsageError, match=r"line 4, column 4"):
        load_sites_file(write(tmp_path, body))


@pytest.mark.parametrize(
    ("item", "where"),
    [
        ('{name: "A\\0", url: "https://a.com"}', "sites[0].name"),
        ('{name: "A\\nB", url: "https://a.com"}', "sites[0].name"),
        ('{name: A, url: "https://a.com/\\0"}', "sites[0].url"),
        ('{name: A, url: "https://a.com/x\\ty"}', "sites[0].url"),
    ],
)
def test_control_characters_are_refused(tmp_path: Path, item: str, where: str) -> None:
    with pytest.raises(UsageError) as e:
        load_sites_file(write(tmp_path, f"sites: [{item}]"))
    assert f"{where}: Value error, must not contain control characters" in e.value.message


@pytest.mark.parametrize("case", ["missing", "a_folder", "not_utf8"])
def test_unreadable_files_are_refused(tmp_path: Path, case: str) -> None:
    path = {"missing": tmp_path / "nope.yaml", "a_folder": tmp_path}.get(case)
    path = path or write(tmp_path, "sites: []", "utf-16")
    with pytest.raises(UsageError, match="cannot read"):
        load_sites_file(path)


def test_every_mistake_is_reported(tmp_path: Path) -> None:
    body = (
        "sites:\n"
        "  - {name: A, url: ftp://x}\n"
        "  - {name: B, url: 'https://b.com'}\n"
        "  - {name: b, url: 'https://c.com'}\n"
        "  - {url: 'https://d.com', interval_hours: 0}\n"
    )
    with pytest.raises(UsageError) as e:
        load_sites_file(write(tmp_path, body))
    for fragment in (
        "nothing was changed",
        "sites[0].url",
        "sites[2].name: slug 'b' duplicates sites[1]",
        "sites[3].name",
        "sites[3].interval_hours",
    ):
        assert fragment in e.value.message


# --- sync and list --------------------------------------------------------------------------------


async def test_sync_creates_updates_and_never_deletes(db: Database, clock: FixedClock) -> None:
    first = [entry("Acme"), entry("Beta", interval_hours=6)]
    rows = await sync_sites(db, first, default_interval=24, now=clock.now())
    assert [(r.slug, r.action) for r in rows] == [("acme", "created"), ("beta", "created")]
    created = await site(db)
    assert (created.status, created.browser_mode, created.created_at) == (
        "pending",
        "headless",
        clock.now(),
    )

    later = clock.advance(hours=1)
    moved = [entry("ACME", "https://acme.com/other", 12)]
    (row,) = await sync_sites(db, moved, default_interval=24, now=later)
    assert row.action == "updated"
    assert row.changes == (
        "name: 'Acme' -> 'ACME'",
        "interval: 24h -> 12h",
        "url: 'https://acme.com/list' -> 'https://acme.com/other' (needs a new crawl)",
    )
    assert (await site(db)).updated_at == later
    (row,) = await sync_sites(db, moved, default_interval=24, now=clock.advance(hours=1))
    assert (row.action, row.changes) == ("unchanged", ())
    assert (await site(db)).updated_at == later
    assert (await site(db, "beta")).scrape_interval_hours == 6


async def test_only_a_new_url_sends_a_site_back_to_be_crawled(
    db: Database, clock: FixedClock
) -> None:
    await sync_sites(db, [entry("Acme")], default_interval=24, now=clock.now())
    async with db.session() as s, s.begin():
        row = await find_site(s, "acme")
        row.status, row.last_good_count = "active", 40
    await sync_sites(db, [entry("Acme", interval_hours=2)], default_interval=24, now=clock.now())
    assert ((await site(db)).status, (await site(db)).last_good_count) == ("active", 40)
    moved = [entry("Acme", "https://acme.com/list?level=entry", 2)]
    await sync_sites(db, moved, default_interval=24, now=clock.now())
    assert ((await site(db)).status, (await site(db)).last_good_count) == ("pending", None)


@pytest.mark.parametrize("status", ["needs_review", "disabled"])
async def test_sync_leaves_the_state_of_a_site_alone(
    db: Database, clock: FixedClock, status: str
) -> None:
    await sync_sites(db, [entry("Acme")], default_interval=24, now=clock.now())
    async with db.session() as s, s.begin():
        row = await find_site(s, "acme")
        row.status, row.last_good_count = status, 40
    for entries in ([entry("Acme")], [entry("ACME", interval_hours=2)]):
        await sync_sites(db, entries, default_interval=24, now=clock.now())
        found = await site(db)
        assert (found.status, found.last_good_count) == (status, 40)


async def test_sync_of_no_entries(db: Database, clock: FixedClock) -> None:
    await add_site(db)
    assert await sync_sites(db, [], default_interval=24, now=clock.now()) == []
    assert [r.slug for r in await list_sites(db)] == ["acme"]


async def test_list_sites(db: Database, clock: FixedClock) -> None:
    await add_site(db, "beta")
    acme = await add_site(db, "acme")
    async with db.session() as s, s.begin():
        row = await find_site(s, "acme")
        row.last_run_at = clock.now()
        row.next_run_at = clock.now() + timedelta(hours=24)
        await open_review(s, acme, "old", None, clock.now())
        await resolve_review(s, now=clock.now(), by="me", site_id=acme)
        await open_review(s, acme, "blocked", "403", clock.now())
    listed = await list_sites(db)
    assert [r.slug for r in listed] == ["acme", "beta"]
    first = listed[0]
    assert (first.name, first.url, first.status, first.browser_mode) == (
        "acme",
        "https://acme.com",
        "active",
        "headless",
    )
    assert (first.scrape_interval_hours, first.open_review) == (24, "blocked")
    assert (first.last_run_at, first.next_run_at) == (
        clock.now(),
        clock.now() + timedelta(hours=24),
    )
    assert (listed[1].last_run_at, listed[1].next_run_at, listed[1].open_review) == (
        None,
        None,
        None,
    )


async def test_find_site(db: Database) -> None:
    site_id = await add_site(db)
    assert (await site(db)).id == site_id
    with pytest.raises(NotFound, match="no such site: nope"):
        await site(db, "nope")


# --- the review queue -----------------------------------------------------------------------------


async def test_one_open_item_per_site(db: Database, clock: FixedClock) -> None:
    site_id = await add_site(db)
    async with db.session() as s, s.begin():
        first = await open_review(s, site_id, "blocked", "403", clock.now())
        later = clock.advance(hours=1)
        assert await mark_needs_review(s, site_id, "validation_failed", "bad", later) == first
    (item,) = await list_open_items(db)
    assert (item.id, item.site, item.reason, item.detail) == (
        first,
        "acme",
        "validation_failed",
        "bad",
    )
    assert (item.occurrences, item.opened_at, item.updated_at) == (
        2,
        later - timedelta(hours=1),
        later,
    )
    assert (await site(db)).status == "needs_review"
    async with db.session() as s, s.begin():
        assert await resolve_review(s, now=clock.now(), by="me", site_id=site_id) == [first]
        assert await resolve_review(s, now=clock.now(), by="me", site_id=site_id) == []
        assert await open_review(s, site_id, "blocked", None, clock.now()) != first
        assert await s.scalar(select(func.count()).select_from(ReviewItem)) == 2


async def test_resolving_needs_an_item_or_a_site(db: Database, clock: FixedClock) -> None:
    async with db.session() as s, s.begin():
        with pytest.raises(ValueError, match="item_id or site_id"):
            await resolve_review(s, now=clock.now(), by="me")


async def test_open_items_come_oldest_first(db: Database, clock: FixedClock) -> None:
    acme, beta = await add_site(db, "acme"), await add_site(db, "beta")
    async with db.session() as s, s.begin():
        await open_review(s, beta, "blocked", None, clock.now())
        await open_review(s, acme, "blocked", None, clock.advance(hours=1))
    assert [i.site for i in await list_open_items(db)] == ["beta", "acme"]


async def test_resolve_item(db: Database, clock: FixedClock) -> None:
    site_id = await add_site(db, status="needs_review")
    async with db.session() as s, s.begin():
        item_id = await open_review(s, site_id, "crawl_failed", "boom", clock.now())
    out = await resolve_item(db, item_id, by="me", note="ok", now=clock.now())
    assert (out.id, out.site, out.site_status, out.note) == (item_id, "acme", "needs_review", "ok")
    assert await list_open_items(db) == []
    async with db.read() as s:
        row = (await s.execute(select(ReviewItem))).scalar_one()
    assert (row.status, row.resolved_by, row.resolution_note, row.resolved_at) == (
        "resolved",
        "me",
        "ok",
        clock.now(),
    )
    with pytest.raises(NotFound):
        await resolve_item(db, item_id, by="me", note=None, now=clock.now())


async def test_voiding_a_site_twice_keeps_one_item(db: Database, clock: FixedClock) -> None:
    await add_site(db)
    first = await void_site(db, "acme", by="me", now=clock.now(), reason="bad data")
    second = await void_site(db, "acme", by="me", now=clock.now())
    assert (first.site, first.status, first.reason) == ("acme", "needs_review", "bad data")
    assert first.item_id == second.item_id
    assert (await site(db)).status == "needs_review"
    (item,) = await list_open_items(db)
    assert (item.reason, item.detail, item.occurrences) == ("manual_void", "manual", 2)
    with pytest.raises(NotFound):
        await void_site(db, "nope", by="me", now=clock.now())


# --- two writers at once: real connections that really commit -------------------------------------


@pytest.fixture
async def pooled(engine: object, db_url: str) -> AsyncIterator[tuple[Database, str]]:
    """A database and a prefix for slugs; whatever carries the prefix is deleted."""
    database = Database.from_settings(DbSettings(), url=db_url)
    prefix = f"t{uuid.uuid4().hex}"
    yield database, prefix
    async with database.session() as s, s.begin():
        await s.execute(delete(Site).where(Site.slug.startswith(prefix)))
    await database.dispose()


async def test_two_syncs_at_once(pooled: tuple[Database, str], clock: FixedClock) -> None:
    db, prefix = pooled
    entries = [entry(f"{prefix} {n}") for n in range(3)]

    async def sync(order: list[SiteEntry]) -> list[str]:
        rows = await sync_sites(db, order, default_interval=24, now=clock.now())
        return [r.action for r in rows]

    queued = text(
        "SELECT count(*) FROM pg_locks l JOIN pg_database d ON d.oid = l.database "
        "WHERE NOT l.granted AND d.datname = current_database()"
    )
    async with db.session() as blocker:
        # Holds back inserts but not reads, so that both syncs are under way before either writes.
        await blocker.execute(text("LOCK TABLE sites IN EXCLUSIVE MODE"))
        both = asyncio.gather(sync(entries), sync(entries[::-1]))
        async with asyncio.timeout(10), db.read() as s:
            while await s.scalar(queued) < 2:  # noqa: ASYNC110 (Postgres gives no event)
                await asyncio.sleep(0.02)
        await blocker.commit()
    assert sorted(await both) == [["created"] * 3, ["unchanged"] * 3]


async def test_two_reviews_at_once(pooled: tuple[Database, str], clock: FixedClock) -> None:
    db, prefix = pooled
    site_id = await add_site(db, prefix)
    async with db.session() as first, db.session() as second:
        item_id = await mark_needs_review(first, site_id, "blocked", None, clock.now())

        async def other() -> int:
            found = await mark_needs_review(second, site_id, "degraded", None, clock.now())
            await second.commit()
            return found

        waiting = asyncio.create_task(other())
        done, _ = await asyncio.wait({waiting}, timeout=0.2)
        assert not done  # it waits for the first writer
        await first.commit()
        assert await waiting == item_id
    async with db.read() as s:
        items = (await s.execute(select(ReviewItem).where(ReviewItem.site_id == site_id))).scalars()
        assert [(i.status, i.occurrences) for i in items] == [("open", 2)]


# --- imports and settings -------------------------------------------------------------------------


def run_python(code: str) -> None:
    done = subprocess.run(
        [sys.executable, "-c", code],
        check=False,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize(
    "first",
    [
        "lynxlib.registry.models",
        "lynxlib.registry.service",
        "lynxlib.review.models",
        "lynxlib.review.service",
    ],
)
def test_either_block_can_be_imported_first(first: str) -> None:
    run_python(
        f"import {first}\n"
        "import lynxlib.registry.service, lynxlib.review.service\n"
        "from sqlalchemy.orm import configure_mappers\n"
        "from lynxlib.db import Base\n"
        "configure_mappers()\n"
        "assert {'sites', 'review_items'} <= {t.name for t in Base.metadata.sorted_tables}\n"
    )


def test_review_models_alone_bring_the_table_they_point_at() -> None:
    run_python(
        "import lynxlib.review.models\n"
        "from lynxlib.db import Base\n"
        "assert [t.name for t in Base.metadata.sorted_tables] == ['sites', 'review_items']\n"
    )


def test_the_app_settings_bring_no_tables() -> None:
    run_python(
        "import lynxlib.deps\n"
        "from lynxlib.db import Base\n"
        "assert not {'sites', 'review_items'} & set(Base.metadata.tables)\n"
    )


def test_registry_settings_are_part_of_the_app_settings() -> None:
    settings = Settings(_env_file=None)
    assert isinstance(settings, RegistrySettings)
    assert (settings.scrape_default_interval_h, settings.sites_file) == (24, Path("sites.yaml"))


@pytest.mark.parametrize("value", [0, 24 * 30 + 1])
def test_unusable_default_interval_is_refused(value: int) -> None:
    with pytest.raises(ValidationError):
        RegistrySettings(_env_file=None, scrape_default_interval_h=value)
