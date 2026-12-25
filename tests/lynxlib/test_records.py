"""Syncing scraped records into an app's table, its change log and its vectors."""

from __future__ import annotations

import asyncio
import logging
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from example import LISTINGS, Listing, ListingChange, embed_text, normalize
from pydantic import ValidationError
from sqlalchemy import delete, event, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine

from lynxlib.core.clock import FixedClock
from lynxlib.core.errors import LLMCallError, NotFound
from lynxlib.db import Database, DbSettings
from lynxlib.deps import Settings
from lynxlib.llm.fake import FakeLLM
from lynxlib.llm.settings import LLMSettings
from lynxlib.llm.types import EmbedTask, Usage
from lynxlib.records import embed as embed_module
from lynxlib.records.embed import backfill_embeddings, embed_records
from lynxlib.records.record import (
    InvalidRecord,
    RecordTypeError,
    content_hash,
    diff_values,
    embed_hash_of,
    record_id,
)
from lynxlib.records.settings import RecordSettings
from lynxlib.records.sync import SyncResult, sync
from lynxlib.registry.models import Site
from lynxlib.scripts.models import ScrapeRun

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 1, 10, 12, tzinfo=UTC)
SETTINGS = RecordSettings(_env_file=None)


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock()


def llm_with(**settings: Any) -> FakeLLM:
    return FakeLLM(settings=LLMSettings(_env_file=None, **settings))


@pytest.fixture
def llm() -> FakeLLM:
    return llm_with()


def rec(i: int, **kw: Any) -> dict[str, Any]:
    return {"title": f"Item {i}", "url": f"https://x.com/items/{i}", "location": "Berlin", **kw}


async def make_site(db: Database, slug: str = "acme", interval: int = 24) -> int:
    async with db.session() as s, s.begin():
        site = Site(
            slug=slug,
            name="Acme",
            url="https://x.com/items",
            status="active",
            scrape_interval_hours=interval,
        )
        s.add(site)
        await s.flush()
        return site.id


async def run(db: Database, site_id: int, records: list[Any], clock: FixedClock) -> SyncResult:
    return await sync(db, LISTINGS, site_id, records, now=clock.now(), settings=SETTINGS)


async def listing(db: Database, n: int) -> Listing:
    async with db.read() as s:
        query = select(Listing).where(Listing.url == f"https://x.com/items/{n}")
        return (await s.execute(query)).scalar_one()


async def listings(db: Database) -> list[Listing]:
    async with db.read() as s:
        return list((await s.execute(select(Listing).order_by(Listing.url))).scalars())


async def changes(db: Database) -> list[ListingChange]:
    async with db.read() as s:
        return list((await s.execute(select(ListingChange).order_by(ListingChange.id))).scalars())


# --- ids, hashes and diffs ------------------------------------------------------------------------


def test_ids_and_hashes_match_the_original() -> None:
    # Computed once with the functions of the code this was ported from.
    tracked = "HTTPS://Acme.com:443/j/1?utm_source=x&b=2&a=1&page=8#frag"
    assert record_id(tracked, "Acme", "Dev") == "ed34c62342e9dd241269ca161e1fbc69"
    worded = "https://x.com/jobs?page=next&ref=mail&q=a%20b"
    assert record_id(worded, "Acme", "Dev") == "fe8897ad6a14268ec52e77650667e1a6"
    assert record_id(None, "  Acme   Corp ", "Senior  DEV") == "b2ca53cb2e397177eae91b80bb5ba9e0"
    assert record_id("ftp://x.com/a", "Acme", "Dev") == "43cf1e18a2fd334c726088486cfe5a07"
    values = {
        "title": "Ingénieur Dev",
        "url": "https://acme.com/j/1",
        "company": "Acme",
        "location": "Zürich, Switzerland",
        "job_type": None,
        "salary_text": "CHF 100k - 120k",
        "description": "Do things",
        "experience_level": None,
        "skills": ["python", "sql"],
        "posted_date": "2026-01-02",
        "extra": {"a": [1, 2.5, None, True], "team": "core"},
        "country": "CH",
    }
    wanted = "fd1eae5b750a0c2fd1f8404fbab3a4e41fc5ec4ba103b8c5ca8443a250ab818e"
    assert content_hash(values) == wanted


def test_an_unreadable_url_does_not_stop_an_id_being_made() -> None:
    assert record_id("http://[", "Acme", "Dev") == record_id(None, "Acme", "Dev")
    with pytest.raises(ValueError, match="fallback"):
        record_id(None)


def test_the_example_record_type() -> None:
    values = normalize(
        {"title": " Senior <b>Engineer</b> ", "extra": {"a": 1}, "team": "core"},
        {"name": "Acme"},
        NOW,
    )
    assert (values["title"], values["company"]) == ("Senior Engineer", "Acme")
    assert values["extra"] == {"a": 1, "team": "core"}
    base = {"title": "Dev", "skills": ["B", "a"], "description": "d"}

    def made(**kw: Any) -> dict[str, Any]:
        return normalize({**base, **kw}, {"name": "Acme"}, NOW)

    assert made()["content_hash"] == made(skills=["A", "b"])["content_hash"]
    assert made()["content_hash"] != made(extra={"k": 1})["content_hash"]
    assert embed_text(made()) == embed_text(made(posted_date="2026-01-01"))
    with pytest.raises(InvalidRecord) as e:
        made(url="/relative")
    assert e.value.reason == "bad_url"


def test_diff_values() -> None:
    fields = ("title", "location", "description", "skills", "openings", "closes_at")
    old = {"title": "Dev", "skills": ["A", "b"], "description": "x" * 10, "openings": 1}
    new = {
        "title": " Dev ",
        "skills": ["B", "a"],
        "description": "y" * 10,
        "location": "Paris",
        "openings": 2,
        "closes_at": NOW,
        "extra": {"k": 1},
    }
    assert diff_values(fields, old, new, 5) == {
        "description": {"old": "xxxxx…", "new": "yyyyy…"},
        "location": {"old": None, "new": "Paris"},
        "openings": {"old": 1, "new": 2},
        "closes_at": {"old": None, "new": str(NOW)},
    }
    assert diff_values(("skills",), old, {"skills": ["A", "c"]}, 50) == {
        "skills": {"old": ["A", "b"], "new": ["A", "c"]}
    }
    assert diff_values(("flag",), {"flag": True}, {"flag": False}, 5) == {
        "flag": {"old": True, "new": False}
    }
    assert diff_values(fields, {}, {}, 5) == {}


# --- sync -----------------------------------------------------------------------------------------


async def test_add_then_identical_resync_is_noop(db: Database, clock: FixedClock) -> None:
    sid = await make_site(db)
    records = [rec(i, description="d", skills=["Go"]) for i in range(5)]
    first = await run(db, sid, records, clock)
    assert (first.added, first.valid, len(first.embed_ids), len(first.changes)) == (5, 5, 5, 5)
    assert first.changes[0][0] == "added"
    assert (await listing(db, 1)).company == "Acme"  # the site's name, as the default
    clock.advance(hours=1)
    again = await run(db, sid, records, clock)
    assert (again.added, again.updated, again.removed, again.reactivated) == (0, 0, 0, 0)
    assert (again.unchanged, again.changes, again.embed_ids) == (5, [], [])
    assert len(await changes(db)) == 5
    assert (await listing(db, 1)).last_seen_at == clock.now()
    async with db.read() as s:
        site = (await s.execute(select(Site))).scalar_one()
    assert (site.last_good_count, site.last_run_at, site.updated_at) == (
        5,
        clock.now(),
        clock.now(),
    )
    assert site.next_run_at == clock.now() + timedelta(hours=24)


async def test_an_unknown_site_is_refused(db: Database, clock: FixedClock) -> None:
    with pytest.raises(NotFound, match="999999"):
        await run(db, 999999, [rec(1)], clock)


async def test_whitespace_and_skill_order_are_not_updates(db: Database, clock: FixedClock) -> None:
    sid = await make_site(db)
    await run(db, sid, [rec(1, description="Hello world", skills=["Python", "SQL"])], clock)
    spaced = rec(1, description="  Hello \n\n  world  ", skills=["sql", "PYTHON"])
    result = await run(db, sid, [spaced], clock)
    assert (result.updated, result.unchanged) == (0, 1)
    assert [c.kind for c in await changes(db)] == ["added"]


async def test_content_change_records_an_update_with_its_diff(
    db: Database, clock: FixedClock
) -> None:
    sid = await make_site(db)
    await run(db, sid, [rec(1, salary_text="$100,000 a year")], clock)
    result = await run(db, sid, [rec(1, salary_text="$120,000 a year")], clock)
    assert result.updated == 1
    change = (await changes(db))[-1]
    assert change.kind == "updated"
    assert change.diff == {"salary_text": {"old": "$100,000 a year", "new": "$120,000 a year"}}
    row = await listing(db, 1)
    assert result.changes == [("updated", row.id)]
    assert row.salary_min == 120_000  # derived columns are refreshed


async def test_fill_once_columns_are_written_only_while_empty(
    db: Database, clock: FixedClock
) -> None:
    sid = await make_site(db)
    await run(db, sid, [rec(1)], clock)
    assert (await listing(db, 1)).posted_date is None
    result = await run(db, sid, [rec(1, posted_date="2026-01-02")], clock)
    assert result.updated == 0
    first = await listing(db, 1)
    assert first.posted_date == "2026-01-02" and first.posted_at is not None
    result = await run(db, sid, [rec(1, posted_date="2026-01-04")], clock)
    assert result.updated == 0
    assert (await listing(db, 1)).posted_date == "2026-01-02"
    assert [c.kind for c in await changes(db)] == ["added"]


async def test_extra_is_overwritten_silently(db: Database, clock: FixedClock) -> None:
    sid = await make_site(db)
    await run(db, sid, [rec(1, dept="A")], clock)
    result = await run(db, sid, [rec(1, dept="B")], clock)
    assert (result.updated, result.unchanged, result.changes) == (0, 1, [])
    assert (await listing(db, 1)).extra == {"dept": "B"}
    assert len(await changes(db)) == 1


async def test_long_text_is_cut_in_the_diff(db: Database, clock: FixedClock) -> None:
    sid = await make_site(db)
    await run(db, sid, [rec(1, description="x" * 500)], clock)
    result = await run(db, sid, [rec(1, description="y" * 500)], clock)
    assert result.embed_ids == [(await listing(db, 1)).id]
    diff = (await changes(db))[-1].diff["description"]
    assert diff["old"] == "x" * SETTINGS.diff_text_max + "…"
    assert diff["new"] == "y" * SETTINGS.diff_text_max + "…"


async def test_removal_after_n_misses_then_reactivation(db: Database, clock: FixedClock) -> None:
    sid = await make_site(db)
    await run(db, sid, [rec(1), rec(2)], clock)
    for k in range(1, SETTINGS.scrape_misses_to_remove):
        result = await run(db, sid, [rec(2)], clock)
        row = await listing(db, 1)
        assert (result.removed, row.is_active, row.miss_count, row.removed_at) == (0, True, k, None)
    result = await run(db, sid, [rec(2)], clock)
    row = await listing(db, 1)
    assert result.removed == 1 and not row.is_active and row.removed_at == clock.now()
    assert result.changes == [("removed", row.id)]
    last = (await changes(db))[-1]
    assert (last.kind, last.reactivated) == ("removed", False)
    assert (await run(db, sid, [rec(2)], clock)).removed == 0  # already inactive
    clock.advance(days=1)
    result = await run(db, sid, [rec(1), rec(2)], clock)
    row = await listing(db, 1)
    assert (result.added, result.reactivated) == (1, 1)
    assert row.is_active and row.miss_count == 0 and row.removed_at is None
    assert row.first_seen_at < clock.now()
    last = (await changes(db))[-1]
    assert (last.kind, last.reactivated) == ("added", True)


async def test_seen_again_resets_the_miss_count(db: Database, clock: FixedClock) -> None:
    sid = await make_site(db)
    await run(db, sid, [rec(1), rec(2)], clock)
    await run(db, sid, [rec(2)], clock)
    assert (await listing(db, 1)).miss_count == 1
    await run(db, sid, [rec(1), rec(2)], clock)
    assert (await listing(db, 1)).miss_count == 0


async def test_invalid_records_are_counted_and_duplicates_collapsed(
    db: Database, clock: FixedClock
) -> None:
    sid = await make_site(db)
    records = [rec(1), rec(1), {"url": "https://x.com/items/9"}, rec(3, url="ftp://bad"), "junk"]
    result = await run(db, sid, records, clock)
    assert (result.added, result.valid, result.invalid) == (1, 2, 3)
    assert result.invalid_reasons == {"missing_title": 1, "bad_url": 1, "not_a_dict": 1}


async def test_the_change_log_names_the_run(db: Database, clock: FixedClock) -> None:
    sid = await make_site(db)
    async with db.session() as s, s.begin():
        scrape = ScrapeRun(site_id=sid, started_at=clock.now())
        s.add(scrape)
    await sync(db, LISTINGS, sid, [rec(1)], now=clock.now(), settings=SETTINGS, run_id=scrape.id)
    assert [(c.scrape_run_id, c.site_id) for c in await changes(db)] == [(scrape.id, sid)]


async def test_text_the_database_cannot_hold_does_not_fail_the_sync(
    db: Database, clock: FixedClock
) -> None:
    sid = await make_site(db)
    odd = rec(
        1,
        title="Dev\x00eloper",
        description="a\ud800b",
        skills=["G\x00o", "\udfff"],
        extra={"k\x00": ["v\ud800", {"n": float("nan")}]},
        note="x\x00",
    )
    result = await run(db, sid, [odd, rec(2)], clock)
    assert (result.added, result.invalid) == (2, 0)
    row = await listing(db, 1)
    assert (row.title, row.description) == ("Developer", "a�b")
    assert row.skills == ["Go", "�"]
    assert row.extra == {"k": ["v�", {"n": None}], "note": "x"}


def _fails_on_item_1(raw: Any, defaults: Any, now: datetime) -> dict[str, Any]:
    if raw["title"] == "Item 1":
        raise KeyError("oops")
    return normalize(raw, defaults, now)


async def test_a_record_that_breaks_normalize_counts_as_invalid(
    db: Database, clock: FixedClock, caplog: pytest.LogCaptureFixture
) -> None:
    sid = await make_site(db)
    kind = replace(LISTINGS, normalize=_fails_on_item_1)
    result = await sync(db, kind, sid, [rec(1), rec(2)], now=clock.now(), settings=SETTINGS)
    assert (result.added, result.invalid_reasons) == (1, {"normalize_error": 1})
    assert "KeyError" in str([r.__dict__ for r in caplog.records])


async def test_a_normalize_that_breaks_on_everything_changes_nothing(
    db: Database, clock: FixedClock
) -> None:
    sid = await make_site(db)
    await run(db, sid, [rec(1)], clock)
    kind = replace(LISTINGS, normalize=_fails_on_item_1)
    with pytest.raises(KeyError):
        await sync(db, kind, sid, [rec(1)], now=clock.now(), settings=SETTINGS)
    row = await listing(db, 1)
    assert (row.miss_count, row.is_active) == (0, True)


async def test_a_record_that_cannot_be_read_is_never_counted_as_missing(
    db: Database, clock: FixedClock, caplog: pytest.LogCaptureFixture
) -> None:
    sid = await make_site(db)
    await run(db, sid, [rec(1), rec(2), rec(3)], clock)
    await run(db, sid, [rec(1), rec(2)], clock)  # item 3 has one miss before the errors start
    kind = replace(LISTINGS, normalize=_fails_on_item_1)
    for _ in range(SETTINGS.scrape_misses_to_remove + 1):
        result = await sync(
            db, kind, sid, [rec(1), rec(2, description="new")], now=clock.now(), settings=SETTINGS
        )
        assert result.removed == 0
    first, second, third = await listings(db)
    assert (first.is_active, first.miss_count) == (True, 0)
    assert second.description == "new"  # what could be read is still written
    assert (third.is_active, third.miss_count) == (True, 1)
    assert "nothing is counted as missing" in caplog.text
    await run(db, sid, [rec(2)], clock)
    assert [r.miss_count for r in await listings(db)] == [1, 0, 2]


async def test_a_partly_read_scrape_does_not_lower_the_last_good_count(
    db: Database, clock: FixedClock
) -> None:
    sid = await make_site(db)
    await run(db, sid, [rec(i) for i in range(3)], clock)
    broken = replace(LISTINGS, normalize=_fails_on_item_1)

    async def last_good(records: list[Any]) -> int | None:
        await sync(db, broken, sid, records, now=clock.now(), settings=SETTINGS)
        async with db.read() as s:
            return await s.scalar(select(Site.last_good_count).where(Site.id == sid))

    assert await last_good([rec(0), rec(1)]) == 3
    assert await last_good([rec(1), *(rec(i) for i in range(2, 7))]) == 5  # it may still rise
    assert await last_good([rec(0)]) == 1  # all read, so the fall is real


async def test_a_scope_rule_that_breaks_counts_no_misses(db: Database, clock: FixedClock) -> None:
    sid = await make_site(db)
    await run(db, sid, [rec(1), rec(2)], clock)

    def breaks_on_item_1(values: Any) -> str | None:
        if values["title"] == "Item 1":
            raise KeyError("oops")
        return None

    kind = replace(LISTINGS, in_scope=breaks_on_item_1)
    result = await sync(db, kind, sid, [rec(1), rec(2)], now=clock.now(), settings=SETTINGS)
    assert (result.invalid_reasons, result.valid) == ({"normalize_error": 1}, 1)
    assert (await listing(db, 1)).miss_count == 0


async def test_an_empty_scrape_counts_misses_and_removes_at_the_limit(
    db: Database, clock: FixedClock
) -> None:
    sid = await make_site(db)
    await run(db, sid, [rec(1), rec(2)], clock)
    for k in range(1, SETTINGS.scrape_misses_to_remove):
        assert (await run(db, sid, [], clock)).removed == 0
        assert [(r.is_active, r.miss_count) for r in await listings(db)] == [(True, k)] * 2
    assert (await run(db, sid, [], clock)).removed == 2
    assert [r.is_active for r in await listings(db)] == [False, False]


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"content_fields": ("title", "nope")}, "content_fields.*nope"),
        ({"fill_once": ("posted",)}, "fill_once.*posted"),
        ({"fill_once": ("title",)}, "both.*title"),
    ],
)
def test_a_record_type_names_real_columns_once(fields: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        replace(LISTINGS, **fields)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda v: {k: x for k, x in v.items() if k != "posted_at"}, "posted_at"),
        (lambda v: {k: x for k, x in v.items() if k != "content_hash"}, "content_hash"),
        (lambda v: {**v, "salry": 1}, "salry"),
        (lambda v: None, "mapping"),
    ],
)
async def test_a_normalize_with_the_wrong_columns_fails_the_sync(
    db: Database, clock: FixedClock, change: Any, message: str
) -> None:
    sid = await make_site(db)

    def wrong_for_item_2(raw: Any, defaults: Any, now: datetime) -> Any:
        values = normalize(raw, defaults, now)
        return change(values) if raw["title"] == "Item 2" else values

    kind = replace(LISTINGS, normalize=wrong_for_item_2)
    with pytest.raises(RecordTypeError, match=message):
        await sync(db, kind, sid, [rec(1), rec(2)], now=clock.now(), settings=SETTINGS)
    assert await listings(db) == []


async def test_a_number_that_is_not_finite_stays_text_where_it_is_read_as_text(
    db: Database, clock: FixedClock
) -> None:
    sid = await make_site(db)
    await run(db, sid, [rec(1, location=float("nan"), score=float("inf"))], clock)
    row = await listing(db, 1)
    assert (row.location, row.extra) == ("nan", {"score": None})


def _no_senior(values: Any) -> str | None:
    return "senior" if "Senior" in values["title"] else None


async def test_what_is_out_of_scope_is_not_stored_but_counts_as_valid(
    db: Database, clock: FixedClock
) -> None:
    sid = await make_site(db)
    kind = replace(LISTINGS, in_scope=_no_senior)
    records = [rec(1), rec(2, title="Senior Item"), rec(3)]
    result = await sync(db, kind, sid, records, now=clock.now(), settings=SETTINGS)
    # every record counts towards the size checks, or narrowing would look like a broken scrape
    assert (result.valid, result.added, result.out_of_scope) == (3, 2, {"senior": 1})
    assert [r.title for r in await listings(db)] == ["Item 1", "Item 3"]
    nothing = await sync(db, kind, sid, records[1:2], now=clock.now(), settings=SETTINGS)
    assert nothing.added == 0


async def test_a_better_parser_rewrites_stored_rows_without_a_change(
    db: Database, clock: FixedClock
) -> None:
    sid = await make_site(db)
    await run(db, sid, [rec(1, salary_text="$100,000")], clock)
    async with db.session() as s, s.begin():
        await s.execute(update(Listing).values(salary_min=1, content_hash="old-parser"))
    result = await run(db, sid, [rec(1, salary_text="$100,000")], clock)
    assert (await listing(db, 1)).salary_min == 100_000
    assert (result.updated, [c.kind for c in await changes(db)]) == (0, ["added"])


async def test_embed_ids_follow_the_embedded_text(
    db: Database, clock: FixedClock, llm: FakeLLM
) -> None:
    sid = await make_site(db)
    await run(db, sid, [rec(1, description="one")], clock)
    row = await listing(db, 1)
    await embed_records(db, llm, LISTINGS, [row.id])
    result = await run(db, sid, [rec(1, description="one", dept="x")], clock)
    assert result.embed_ids == []  # extra is not embedded text
    result = await run(db, sid, [rec(1, description="two")], clock)
    assert result.embed_ids == [row.id]


@contextmanager
def count_statements(engine: AsyncEngine) -> Iterator[list[str]]:
    seen: list[str] = []

    def hook(conn: Any, cur: Any, stmt: str, *a: Any) -> None:
        seen.append(stmt)

    event.listen(engine.sync_engine, "before_cursor_execute", hook)
    try:
        yield seen
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", hook)


async def test_statement_count_is_constant(
    db: Database, engine: AsyncEngine, clock: FixedClock
) -> None:
    counts = []
    for slug, n in (("small", 10), ("large", 200)):
        sid = await make_site(db, slug)
        records = [rec(i, description="d", url=f"https://{slug}.com/{i}") for i in range(n)]
        changed = [{**r, "description": "e"} for r in records]
        with count_statements(engine) as seen:
            await run(db, sid, records, clock)
            await run(db, sid, changed, clock)
            await run(db, sid, changed[:-2], clock)
        counts.append(len(seen))
    assert counts[0] == counts[1]


# --- two syncs at once: real connections that really commit ---------------------------------------


@pytest.fixture
async def pooled(engine: object, db_url: str) -> AsyncIterator[tuple[Database, str]]:
    """A database and a prefix for slugs; sites with the prefix are deleted, and their rows."""
    database = Database.from_settings(DbSettings(), url=db_url)
    prefix = f"t{uuid.uuid4().hex}"
    yield database, prefix
    async with database.session() as s, s.begin():
        await s.execute(delete(Site).where(Site.slug.startswith(prefix)))
    await database.dispose()


async def test_sites_that_list_one_url_do_not_both_add_it(
    pooled: tuple[Database, str], clock: FixedClock
) -> None:
    db, prefix = pooled
    sites = [await make_site(db, f"{prefix}-{n}") for n in (1, 2)]
    shared = [rec(1, url=f"https://x.com/{prefix}")]
    queued = text(
        "SELECT count(*) FROM pg_locks l JOIN pg_database d ON d.oid = l.database "
        "WHERE NOT l.granted AND d.datname = current_database()"
    )
    async with db.session() as blocker:
        # Holds back writes but not reads, so that both syncs are under way before either writes.
        await blocker.execute(text("LOCK TABLE listings IN EXCLUSIVE MODE"))
        both = asyncio.gather(*(run(db, sid, shared, clock) for sid in sites))
        async with asyncio.timeout(10), db.read() as s:
            while await s.scalar(queued) < 2:  # noqa: ASYNC110 (Postgres gives no event)
                await asyncio.sleep(0.02)
        await blocker.commit()
    results = await both
    assert sorted(r.added for r in results) == [0, 1]
    async with db.read() as s:
        query = select(func.count()).where(ListingChange.site_id.in_(sites))
        assert await s.scalar(query) == 1


# --- vectors --------------------------------------------------------------------------------------


async def seed(db: Database, clock: FixedClock, n: int = 3, slug: str = "acme") -> list[str]:
    sid = await make_site(db, slug)
    records = [rec(i, description=f"d{i}", url=f"https://{slug}.com/{i}") for i in range(n)]
    return (await run(db, sid, records, clock)).embed_ids


async def vectors(db: Database) -> int:
    return sum(r.embedding is not None for r in await listings(db))


async def test_embed_records_stores_vector_hash_and_model(
    db: Database, clock: FixedClock, llm: FakeLLM
) -> None:
    ids = await seed(db, clock)
    out = await embed_records(db, llm, LISTINGS, ids)
    assert (out.embedded, out.skipped) == (3, None)
    for row in await listings(db):
        assert row.embedding is not None and len(row.embedding) == 1024
        stored = {c.name: getattr(row, c.name) for c in Listing.__table__.columns}
        assert row.embed_hash == embed_hash_of(embed_text(stored))
        assert row.embedded_with == llm.embed_id
    assert len(llm.calls) == 1  # one embed call for the whole set
    assert (await embed_records(db, llm, LISTINGS, [])).embedded == 0


async def test_disabled_and_failing_calls_are_soft(
    db: Database, clock: FixedClock, llm: FakeLLM, caplog: pytest.LogCaptureFixture
) -> None:
    ids = await seed(db, clock)
    caplog.set_level(logging.INFO, logger="lynx.records")
    llm.enabled = False
    assert (await embed_records(db, llm, LISTINGS, ids)).skipped == "llm_disabled"
    assert "LLM calls are disabled" in caplog.text
    llm.enabled = True

    async def boom(*a: object, **k: object) -> list[list[float]]:
        raise LLMCallError("down")

    llm.embed = boom  # type: ignore[method-assign]
    assert (await embed_records(db, llm, LISTINGS, ids)).skipped == "llm_error"
    assert await vectors(db) == 0


async def test_a_failed_batch_keeps_the_batches_before_it(
    db: Database, clock: FixedClock, llm: FakeLLM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A daily quota runs out mid-run: what was already embedded must still be stored."""
    ids = await seed(db, clock, 5)
    monkeypatch.setattr(embed_module, "BATCH", 2)
    real = llm._embed_batch
    calls = 0

    async def second_fails(texts: list[str], task: EmbedTask) -> tuple[list[list[float]], Usage]:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise LLMCallError("daily quota exhausted")
        return await real(texts, task)

    llm._embed_batch = second_fails  # type: ignore[method-assign]
    out = await embed_records(db, llm, LISTINGS, ids)
    assert (out.embedded, out.skipped) == (2, "llm_error")
    assert await vectors(db) == 2


async def test_text_over_the_budget_is_left_out_not_fatal(
    db: Database, clock: FixedClock, caplog: pytest.LogCaptureFixture
) -> None:
    sid = await make_site(db)
    records = [rec(1), rec(2, description="long " * 400), rec(3)]
    ids = (await run(db, sid, records, clock)).embed_ids
    out = await embed_records(db, llm_with(llm_budget_embedding=100), LISTINGS, ids)
    assert (out.embedded, out.skipped) == (2, None)
    assert (await listing(db, 2)).embedding is None
    assert (await listing(db, 2)).id in str([r.__dict__ for r in caplog.records])


async def test_a_batch_over_the_budget_is_split_in_halves(db: Database, clock: FixedClock) -> None:
    sid = await make_site(db)
    records = [rec(i, description="long " * 400 if i == 1 else "d") for i in range(4)]
    await run(db, sid, records, clock)
    llm = llm_with(llm_budget_embedding=100)
    assert (await backfill_embeddings(db, llm, LISTINGS)).embedded == 3
    # The half without the large text goes in one call, so three rows take two.
    assert sorted(len(c.messages) for c in llm.calls) == [1, 2]


async def test_a_batch_is_stored_with_one_statement(
    db: Database, engine: AsyncEngine, clock: FixedClock, llm: FakeLLM
) -> None:
    ids = await seed(db, clock)
    with count_statements(engine) as seen:
        assert (await embed_records(db, llm, LISTINGS, ids)).embedded == 3
    assert len([q for q in seen if q.startswith("UPDATE listings")]) == 1


async def test_a_row_that_changed_meanwhile_keeps_no_old_vector(
    db: Database, clock: FixedClock, llm: FakeLLM
) -> None:
    ids = await seed(db, clock, 2)
    real = llm._embed_batch

    async def edits_first(texts: list[str], task: EmbedTask) -> tuple[list[list[float]], Usage]:
        async with db.session() as s, s.begin():
            await s.execute(update(Listing).where(Listing.id == ids[0]).values(title="Renamed"))
        return await real(texts, task)

    llm._embed_batch = edits_first  # type: ignore[method-assign]
    assert (await embed_records(db, llm, LISTINGS, ids)).embedded == 1
    stored = {r.id: r.embedding for r in await listings(db)}
    assert stored[ids[0]] is None and stored[ids[1]] is not None


async def test_backfill_only_what_is_stale(
    db: Database, clock: FixedClock, llm: FakeLLM, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(embed_module, "BATCH", 2)  # so that it takes several pages
    await seed(db, clock, 4)
    await seed(db, clock, 3, "beta")
    assert (await backfill_embeddings(db, llm, LISTINGS, limit=0)).embedded == 0
    assert (await backfill_embeddings(db, llm, LISTINGS, site="beta", limit=2)).embedded == 2
    assert (await backfill_embeddings(db, llm, LISTINGS, site="beta")).embedded == 1
    assert (await backfill_embeddings(db, llm, LISTINGS, site="nowhere")).embedded == 0
    assert (await backfill_embeddings(db, llm, LISTINGS, limit=3)).embedded == 3
    assert (await backfill_embeddings(db, llm, LISTINGS)).embedded == 1
    assert (await backfill_embeddings(db, llm, LISTINGS)).embedded == 0
    async with db.session() as s, s.begin():
        await s.execute(update(Listing).values(embed_hash="old"))
        await s.execute(update(Listing).where(Listing.url == "https://acme.com/0").values(
            is_active=False
        ))  # fmt: skip
    assert (await backfill_embeddings(db, llm, LISTINGS)).embedded == 6
    llm.enabled = False
    async with db.session() as s, s.begin():
        await s.execute(update(Listing).values(embedding=None))
    assert (await backfill_embeddings(db, llm, LISTINGS)).skipped == "llm_disabled"


async def test_a_new_embedding_model_makes_rows_stale(db: Database, clock: FixedClock) -> None:
    await seed(db, clock)
    old, new = (
        llm_with(llm_embed_model="old", llm_embed_query_model="old"),
        llm_with(llm_embed_model="new", llm_embed_query_model="new"),
    )
    assert (await backfill_embeddings(db, old, LISTINGS)).embedded == 3
    assert (await backfill_embeddings(db, old, LISTINGS)).embedded == 0
    assert (await backfill_embeddings(db, new, LISTINGS)).embedded == 3
    assert {r.embedded_with for r in await listings(db)} == {new.embed_id}


# --- imports and settings -------------------------------------------------------------------------


def test_record_settings_are_part_of_the_app_settings() -> None:
    settings = Settings(_env_file=None)
    assert isinstance(settings, RecordSettings)
    assert (settings.scrape_misses_to_remove, settings.diff_text_max) == (3, 200)
    with pytest.raises(ValidationError):
        RecordSettings(_env_file=None, scrape_misses_to_remove=0)


def test_the_app_settings_bring_no_record_tables() -> None:
    code = (
        "import lynxlib.deps\n"
        "from lynxlib.db import Base\n"
        "assert not {'scraper_versions', 'scrape_runs'} & set(Base.metadata.tables)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], check=False, cwd=ROOT, capture_output=True, text=True,
        timeout=60,
    )  # fmt: skip
    assert done.returncode == 0, done.stderr
