"""Scheduled runs of scraper scripts, and the script versions."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid
from collections.abc import AsyncIterator, Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from example import LISTINGS, Listing, ListingChange, normalize
from sqlalchemy import delete, func, select, text, update

from lynxlib.core.clock import FixedClock
from lynxlib.core.errors import ConfigError, Conflict, NotFound
from lynxlib.db import Database, DbSettings
from lynxlib.deps import Settings
from lynxlib.llm.fake import FakeLLM
from lynxlib.llm.settings import LLMSettings
from lynxlib.records.record import RecordTypeError
from lynxlib.records.sync import sync
from lynxlib.registry.models import Site
from lynxlib.review.models import ReviewItem
from lynxlib.review.service import list_open_items
from lynxlib.scripts.executor import ExecResult
from lynxlib.scripts.models import ScrapeRun, ScraperVersion
from lynxlib.scripts.runtime import ScrapeRuntime, judge
from lynxlib.scripts.settings import ScriptSettings
from lynxlib.scripts.versions import activate_version, list_versions, void_version

S = Settings(_env_file=None)  # drop 0.5, invalid 0.2
NOW = FixedClock().now()

SCRIPT = """META = {"slug": "acme", "version": 1, "sdk": 1, "strategy": "api",
        "allowed_domains": ["example.com"]}


def scrape(ctx):
    return [{"title": "A thing", "url": "https://example.com/1"}]
"""


def rec(i: int, **kw: Any) -> dict[str, Any]:
    return {"title": f"Item {i}", "url": f"https://x.com/items/{i}", "description": f"d{i}", **kw}


def good(n: int) -> list[Any]:
    return [rec(i) for i in range(n)]


def ok(n: int) -> ExecResult:
    return ExecResult(good(n), None, None, 7, "")


def fail(kind: str) -> ExecResult:
    return ExecResult([], kind, f"{kind} happened", 3, "tail")


class Stub:
    """An executor that pops canned results (the last one repeats)."""

    def __init__(self, *results: ExecResult | BaseException, delay: float = 0.0) -> None:
        self.results = list(results)
        self.delay = delay
        self.calls: list[str] = []
        self.sources: list[str] = []
        self.paths: list[Path] = []
        self.active = 0
        self.peak = 0

    async def __call__(self, script: Path, **kw: Any) -> ExecResult:
        self.calls.append(kw["site_url"])
        self.paths.append(script)
        self.sources.append(await asyncio.to_thread(script.read_text, encoding="utf-8"))
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(self.delay)
        finally:
            self.active -= 1
        res = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        if isinstance(res, BaseException):
            raise res
        root = kw["site_url"].rsplit("/", 1)[0]  # record ids are distinct per site
        records = [
            {**r, "url": r["url"].replace("https://x.com", root)}
            if isinstance(r, dict) and r.get("url")
            else r
            for r in res.records
        ]
        return replace(res, records=records)


class Hangs:
    """An executor that never answers."""

    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def __call__(self, script: Path, **kw: Any) -> ExecResult:
        self.started.set()
        await asyncio.Event().wait()
        raise AssertionError


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock()


@pytest.fixture
def llm() -> FakeLLM:
    return FakeLLM(settings=LLMSettings(_env_file=None))


async def add_site(
    db: Database,
    slug: str = "acme",
    *,
    status: str = "active",
    source: str | None = SCRIPT,
    versioned: bool = True,
    next_run_at: datetime | None = None,
) -> int:
    async with db.session() as s, s.begin():
        site = Site(
            slug=slug,
            name=slug.title(),
            url=f"https://{slug}.example.com/items",
            status=status,
            next_run_at=next_run_at,
        )
        s.add(site)
        await s.flush()
        if versioned:
            s.add(
                ScraperVersion(
                    site_id=site.id,
                    version=1,
                    status="accepted",
                    strategy="api",
                    allowed_domains=["example.com"],
                    source=source,
                    file_hash=hashlib.sha256(source.encode()).hexdigest() if source else None,
                )
            )
        return site.id


def runtime(
    db: Database,
    llm: FakeLLM,
    clock: FixedClock,
    stub: Any,
    *,
    kind: Any = LISTINGS,
    settings: Settings = S,
    **kw: Any,
) -> tuple[ScrapeRuntime, list[float]]:
    sleeps: list[float] = []

    async def sleep(d: float) -> None:
        sleeps.append(d)

    return (
        ScrapeRuntime(db, llm, clock, kind, settings, executor=stub, sleep=sleep, **kw),
        sleeps,
    )


async def seed(db: Database, site_id: int, n: int, clock: FixedClock) -> None:
    await sync(db, LISTINGS, site_id, good(n), now=clock.now(), settings=S)


async def rows(db: Database, model: Any) -> list[Any]:
    async with db.read() as s:
        return list((await s.execute(select(model).order_by(model.id))).scalars())


async def site_row(db: Database) -> Site:
    [site] = await rows(db, Site)
    return site


async def snapshot(db: Database) -> tuple[list[Any], int]:
    async with db.read() as s:
        columns = select(Listing.id, Listing.miss_count, Listing.is_active, Listing.last_seen_at)
        stored = (await s.execute(columns.order_by(Listing.id))).all()
        n = await s.scalar(select(func.count()).select_from(ListingChange))
    return [tuple(r) for r in stored], n


def events(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.lynx[1] for r in caplog.records if hasattr(r, "lynx")]


# --- the verdict -----------------------------------------------------------------------------


def res(records: list[Any], kind: str | None = None) -> ExecResult:
    return ExecResult(records, kind, "boom" if kind else None, 5, "")


@pytest.mark.parametrize(
    ("result", "last", "is_ok", "reason", "valid", "invalid"),
    [
        (res(good(10)), None, True, None, 10, 0),
        (res(good(10)), 10, True, None, 10, 0),
        (res(good(5)), 10, True, None, 5, 0),  # exactly at the drop threshold
        (res(good(4)), 10, False, "count_drop", 4, 0),
        (res(good(1)), 0, True, None, 1, 0),
        (res([]), 5, False, "zero_records", 0, 0),
        (res([{"title": ""}, "x"]), None, False, "zero_records", 0, 2),
        (res([*good(8), {"title": ""}, {"url": "u"}]), None, True, None, 8, 2),
        (res([*good(7), *[{"title": ""}] * 3]), None, False, "too_many_invalid", 7, 3),
        *[
            (res([], k), 5, False, k, 0, 0)
            for k in ("unreachable", "blocked", "script_error", "guard_violation", "timeout")
        ],
    ],
)
def test_judge(
    result: ExecResult,
    last: int | None,
    is_ok: bool,
    reason: str | None,
    valid: int,
    invalid: int,
) -> None:
    v = judge(result, last, LISTINGS, {"name": "Acme"}, S, NOW)
    assert (v.ok, v.reason, v.valid, v.invalid) == (is_ok, reason, valid, invalid)


def test_judge_counts_a_record_that_breaks_the_record_type_as_invalid() -> None:
    def breaks(raw: Mapping[str, Any], defaults: Any, now: datetime) -> dict[str, Any]:
        if raw["title"] == "Item 1":
            raise KeyError("odd")
        return normalize(raw, defaults, now)

    def scope(values: Mapping[str, Any]) -> str | None:
        if values["title"] == "Item 2":
            raise ZeroDivisionError
        return "elsewhere" if values["title"] == "Item 3" else None

    kind = replace(LISTINGS, normalize=breaks, in_scope=scope)
    v = judge(res(good(10)), None, kind, {"name": "Acme"}, S, NOW)
    assert (v.ok, v.valid, v.invalid) == (True, 8, 2)  # out of scope is valid, as in `sync`


def test_judge_does_not_blame_a_site_for_a_wrong_record_type() -> None:
    kind = replace(LISTINGS, normalize=lambda raw, defaults, now: {"id": "x"})
    with pytest.raises(RecordTypeError):
        judge(res(good(1)), None, kind, {"name": "Acme"}, S, NOW)


# --- one run ---------------------------------------------------------------------------------


async def test_success_writes_the_run_and_the_records_and_embeds_nothing(
    db: Database, llm: FakeLLM, clock: FixedClock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="lynx")
    await add_site(db)
    stub = Stub(ok(5))
    rt, sleeps = runtime(db, llm, clock, stub)
    out = await rt.run_site("acme")
    assert (out.status, out.attempts, out.needs_review) == ("succeeded", 1, False)
    assert out.sync is not None and out.sync.added == 5 and sleeps == []
    [run] = await rows(db, ScrapeRun)
    assert (run.status, run.added, run.records_total, run.records_valid, run.attempts) == (
        "succeeded", 5, 5, 5, 1,
    )  # fmt: skip
    assert run.finished_at is not None and run.duration_ms == 7 and run.id == out.run_id
    assert (run.trigger, run.scraper_version_id is not None) == ("manual", True)
    assert [c.scrape_run_id for c in await rows(db, ListingChange)] == [run.id] * 5
    assert all(r.embedding is None for r in await rows(db, Listing)) and llm.calls == []
    assert (await site_row(db)).last_good_count == 5
    assert "scrape.succeeded" in events(caplog)


async def test_records_are_stamped_when_they_are_saved_not_when_the_run_began(
    db: Database, llm: FakeLLM, clock: FixedClock
) -> None:
    await add_site(db)
    stub = Stub(ok(2))
    began = clock.now()

    async def takes_an_hour(script: Path, **kw: Any) -> ExecResult:
        clock.advance(hours=1)
        return await stub(script, **kw)

    assert (await runtime(db, llm, clock, takes_an_hour)[0].run_site("acme")).status == "succeeded"
    saved = began + timedelta(hours=1)
    assert [r.first_seen_at for r in await rows(db, Listing)] == [saved] * 2
    [run] = await rows(db, ScrapeRun)
    assert (run.started_at, run.finished_at) == (began, saved)


async def test_the_stored_script_is_run_from_a_folder_that_is_removed(
    db: Database, llm: FakeLLM, clock: FixedClock
) -> None:
    await add_site(db)
    stub = Stub(ok(2))
    await runtime(db, llm, clock, stub)[0].run_site("acme")
    assert stub.sources == [SCRIPT]
    assert not stub.paths[0].parent.exists()


async def test_a_script_the_guard_refuses_is_never_written(
    db: Database, llm: FakeLLM, clock: FixedClock
) -> None:
    await add_site(db, source="import os\n" + SCRIPT)
    stub = Stub(ok(2))
    out = await runtime(db, llm, clock, stub)[0].run_site("acme")
    assert (out.status, out.reason, out.needs_review) == ("voided", "guard_violation", True)
    assert stub.calls == []
    [run] = await rows(db, ScrapeRun)
    assert run.error is not None and "import not allowed: os" in run.error


async def test_a_script_runs_in_a_child_process(
    db: Database, llm: FakeLLM, clock: FixedClock
) -> None:
    await add_site(db)
    rt = ScrapeRuntime(db, llm, clock, LISTINGS, S)
    out = await rt.run_site("acme")
    assert (out.status, out.reason) == ("succeeded", None)
    assert [r.title for r in await rows(db, Listing)] == ["A thing"]


async def test_embedding_happens_only_when_allowed(
    db: Database, llm: FakeLLM, clock: FixedClock
) -> None:
    await add_site(db)
    out = await runtime(db, llm, clock, Stub(ok(3)), embed=True)[0].run_site("acme")
    assert out.status == "succeeded"
    assert all(r.embedding is not None and r.embed_hash for r in await rows(db, Listing))


@pytest.mark.parametrize("error", [None, ConfigError("wrong size"), RuntimeError("boom")])
async def test_a_failure_to_embed_does_not_fail_the_run(
    db: Database,
    llm: FakeLLM,
    clock: FixedClock,
    error: Exception | None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="lynx")
    if error is None:
        llm.enabled = False
    else:

        async def broken(*a: object, **k: object) -> None:
            raise error

        monkeypatch.setattr(llm, "embed", broken)
    await add_site(db)
    out = await runtime(db, llm, clock, Stub(ok(3)), embed=True)[0].run_site("acme")
    assert out.status == "succeeded"
    assert [r.status for r in await rows(db, ScrapeRun)] == ["succeeded"]
    assert ("embed.skipped" if error is None else "scrape.embed_failed") in events(caplog)


async def test_retry_then_success(db: Database, llm: FakeLLM, clock: FixedClock) -> None:
    await add_site(db)
    stub = Stub(fail("script_error"), ok(4))
    rt, sleeps = runtime(db, llm, clock, stub)
    out = await rt.run_site("acme")
    assert (out.status, out.attempts) == ("succeeded", 2)
    assert sleeps == [S.scrape_retry_delay_s] and len(stub.calls) == 2
    assert [(r.attempts, r.duration_ms) for r in await rows(db, ScrapeRun)] == [(2, 10)]


async def test_two_failures_void_the_run_and_flag_it_for_review(
    db: Database, llm: FakeLLM, clock: FixedClock
) -> None:
    sid = await add_site(db)
    await seed(db, sid, 3, clock)
    before = await snapshot(db)
    clock.advance(hours=30)
    out = await runtime(db, llm, clock, Stub(fail("script_error")))[0].run_site("acme")
    assert (out.status, out.reason, out.needs_review, out.attempts) == (
        "voided", "script_error", True, 2,
    )  # fmt: skip
    assert await snapshot(db) == before
    [run] = await rows(db, ScrapeRun)
    assert (run.status, run.reason_code, run.attempts) == ("voided", "script_error", 2)
    assert run.error == "script_error happened" and run.finished_at is not None
    site = await site_row(db)
    assert site.status == "needs_review"
    assert site.next_run_at == clock.now() + timedelta(hours=site.scrape_interval_hours)
    assert [(i.status, i.reason_code) for i in await rows(db, ReviewItem)] == [
        ("open", "script_error")
    ]


async def test_an_executor_that_raises_voids_the_run(
    db: Database, llm: FakeLLM, clock: FixedClock
) -> None:
    await add_site(db)
    stub = Stub(RuntimeError("nul \x00 byte"))
    out = await runtime(db, llm, clock, stub)[0].run_site("acme")
    assert (out.status, out.reason) == ("voided", "script_error")
    [run] = await rows(db, ScrapeRun)
    assert run.error is not None and "executor crashed" in run.error


async def test_an_error_text_the_database_cannot_hold_is_cleaned(
    db: Database, llm: FakeLLM, clock: FixedClock
) -> None:
    await add_site(db)
    result = ExecResult([], "script_error", "nul \x00 byte", 1, "")
    out = await runtime(db, llm, clock, Stub(result))[0].run_site("acme")
    assert out.status == "voided"
    assert [r.error for r in await rows(db, ScrapeRun)] == ["nul  byte"]


async def test_a_server_that_cannot_run_scripts_does_not_blame_the_site(
    db: Database, llm: FakeLLM, clock: FixedClock
) -> None:
    await add_site(db)
    rt, _ = runtime(db, llm, clock, Stub(ConfigError("no display")))
    with pytest.raises(ConfigError):
        await rt.run_site("acme")
    assert [(r.status, r.reason_code) for r in await rows(db, ScrapeRun)] == [("failed", "error")]
    site = await site_row(db)
    assert (site.status, site.next_run_at) == ("active", None)  # still due
    assert await rows(db, ReviewItem) == []


async def test_unreachable_needs_a_streak_before_review(
    db: Database, llm: FakeLLM, clock: FixedClock
) -> None:
    await add_site(db)
    rt, _ = runtime(db, llm, clock, Stub(fail("unreachable")))
    for k in range(1, S.scrape_unreachable_streak):
        out = await rt.run_site("acme")
        site = await site_row(db)
        assert (out.status, out.needs_review, site.unreachable_streak) == ("voided", False, k)
        assert site.status == "active"
    out = await rt.run_site("acme")
    assert out.needs_review and (await site_row(db)).status == "needs_review"


@pytest.mark.parametrize(
    ("result", "reason"),
    [
        (ok(4), "count_drop"),
        (ExecResult(good(7) + [{"title": ""}] * 3, None, None, 1, ""), "too_many_invalid"),
        (ok(0), "zero_records"),
    ],
)
async def test_bad_scrapes_are_voided(
    db: Database, llm: FakeLLM, clock: FixedClock, result: ExecResult, reason: str
) -> None:
    sid = await add_site(db)
    await seed(db, sid, 10, clock)
    before = await snapshot(db)
    out = await runtime(db, llm, clock, Stub(result))[0].run_site("acme")
    assert (out.status, out.reason) == ("voided", reason)
    assert await snapshot(db) == before


async def test_a_drop_twice_in_a_row_leaves_every_record_active(
    db: Database, llm: FakeLLM, clock: FixedClock
) -> None:
    sid = await add_site(db)
    await seed(db, sid, 10, clock)
    rt, _ = runtime(db, llm, clock, Stub(ok(2)))
    for _ in range(2):
        assert (await rt.run_site("acme")).reason == "count_drop"
        async with db.session() as s, s.begin():
            await s.execute(update(Site).where(Site.id == sid).values(status="active"))
    stored = await rows(db, Listing)
    assert len(stored) == 10 and all(r.is_active and r.miss_count == 0 for r in stored)
    assert (await site_row(db)).last_good_count == 10
    [item] = await rows(db, ReviewItem)
    assert (item.reason_code, item.occurrences) == ("count_drop", 2)


async def test_a_changed_script_warns_but_runs(
    db: Database, llm: FakeLLM, clock: FixedClock, caplog: pytest.LogCaptureFixture
) -> None:
    await add_site(db)
    async with db.session() as s, s.begin():
        await s.execute(update(ScraperVersion).values(source=SCRIPT + "\n# edited\n"))
    out = await runtime(db, llm, clock, Stub(ok(2)))[0].run_site("acme")
    assert out.status == "succeeded"
    [warning] = [
        r for r in caplog.records if getattr(r, "lynx", ("", ""))[1] == "scrape.hash_changed"
    ]
    assert warning.levelno == logging.WARNING


async def test_skips(db: Database, llm: FakeLLM, clock: FixedClock) -> None:
    await add_site(db, "bare", versioned=False)
    await add_site(db, "empty", source=None)
    await add_site(db, "later", status="pending")
    rt, _ = runtime(db, llm, clock, Stub(ok(1)))
    got = [await rt.run_site(s) for s in ("bare", "empty", "later", "ghost")]
    assert [(o.status, o.reason, o.run_id) for o in got] == [
        ("skipped", "no_scraper", None),
        ("skipped", "script_missing", None),
        ("skipped", "site_pending", None),
        ("skipped", "not_found", None),
    ]
    assert await rows(db, ScrapeRun) == []


async def test_due_slugs(db: Database, llm: FakeLLM, clock: FixedClock) -> None:
    now = clock.now()
    await add_site(db, "never")
    await add_site(db, "past", next_run_at=now - timedelta(minutes=1))
    await add_site(db, "exact", next_run_at=now)
    await add_site(db, "future", next_run_at=now + timedelta(hours=1))
    await add_site(db, "off", status="disabled")
    rt, _ = runtime(db, llm, clock, Stub(ok(1)))
    assert await rt.due_slugs() == ["exact", "never", "past"]
    assert await rt.all_active_slugs() == ["exact", "future", "never", "past"]


def test_settings_without_the_record_settings_are_refused(llm: FakeLLM, clock: FixedClock) -> None:
    with pytest.raises(ConfigError, match="RecordSettings"):
        ScrapeRuntime(None, llm, clock, LISTINGS, ScriptSettings(_env_file=None))  # type: ignore[arg-type]


# --- no run stays `running` ------------------------------------------------------------------


async def test_a_cancelled_run_leaves_no_row_running(
    db: Database, llm: FakeLLM, clock: FixedClock
) -> None:
    await add_site(db)
    hangs = Hangs()
    task = asyncio.create_task(runtime(db, llm, clock, hangs)[0].run_site("acme"))
    await hangs.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    [run] = await rows(db, ScrapeRun)
    assert (run.status, run.reason_code) == ("failed", "cancelled")
    assert run.finished_at is not None
    assert (await site_row(db)).next_run_at is None  # still due
    assert (await runtime(db, llm, clock, Stub(ok(1)))[0].run_site("acme")).status == "succeeded"


async def test_a_sync_that_fails_closes_the_run(
    db: Database, llm: FakeLLM, clock: FixedClock
) -> None:
    def too_long_for_its_column(raw: Any, defaults: Any, now: datetime) -> dict[str, Any]:
        return {**normalize(raw, defaults, now), "salary_min": 10**20}

    await add_site(db)
    kind = replace(LISTINGS, normalize=too_long_for_its_column)
    rt, _ = runtime(db, llm, clock, Stub(ok(2)), kind=kind)
    with pytest.raises(Exception, match=r"numeric|overflow"):
        await rt.run_site("acme")
    [run] = await rows(db, ScrapeRun)
    assert (run.status, run.reason_code) == ("failed", "error")
    assert run.error is not None and len(run.error) <= 2000
    site = await site_row(db)
    assert site.next_run_at == clock.now() + timedelta(hours=site.scrape_interval_hours)


@pytest.mark.parametrize("age_past_allowance", [-60, 60])
async def test_a_row_left_running_by_a_dead_process(
    db: Database, llm: FakeLLM, clock: FixedClock, age_past_allowance: int
) -> None:
    sid = await add_site(db)
    async with db.session() as s, s.begin():
        s.add(ScrapeRun(site_id=sid, status="running", started_at=clock.now()))
    allowed = 2 * S.scrape_timeout_s + S.scrape_retry_delay_s + 900
    clock.advance(seconds=allowed + age_past_allowance)
    out = await runtime(db, llm, clock, Stub(ok(1)))[0].run_site("acme")
    old = (await rows(db, ScrapeRun))[0]
    if age_past_allowance < 0:
        assert (out.status, out.reason, old.status) == ("skipped", "already_running", "running")
    else:
        assert out.status == "succeeded"
        assert (old.status, old.reason_code) == ("failed", "interrupted")
        assert old.finished_at == clock.now()


# --- a result that comes too late -------------------------------------------------------------

STALE_S = 2 * S.scrape_timeout_s + S.scrape_retry_delay_s + 901


@pytest.mark.parametrize("late", [ok(2), fail("script_error")], ids=["good", "failed"])
async def test_the_late_result_of_a_run_taken_over_is_refused(
    db: Database, llm: FakeLLM, clock: FixedClock, late: ExecResult
) -> None:
    await add_site(db)
    newer, _ = runtime(db, llm, clock, Stub(ok(5)))
    stalled = Stub(late)
    seen: list[Any] = []

    async def stalls(script: Path, **kw: Any) -> ExecResult:
        if not seen:
            clock.advance(seconds=STALE_S)
            assert (await newer.run_site("acme")).status == "succeeded"
            seen.extend([await snapshot(db), (await site_row(db)).next_run_at])
        return await stalled(script, **kw)

    out = await runtime(db, llm, clock, stalls)[0].run_site("acme")
    assert (out.status, out.reason, out.sync, out.needs_review) == (
        "discarded", "run_closed", None, False,
    )  # fmt: skip
    assert [await snapshot(db), (await site_row(db)).next_run_at] == seen
    site = await site_row(db)
    assert (site.status, site.last_good_count) == ("active", 5)
    assert await rows(db, ReviewItem) == []
    assert [(r.status, r.reason_code) for r in await rows(db, ScrapeRun)] == [
        ("failed", "interrupted"),
        ("succeeded", None),
    ]


@pytest.mark.parametrize("change", ["voided", "replaced"])
@pytest.mark.parametrize("result", [ok(2), fail("script_error")], ids=["good", "failed"])
async def test_a_version_voided_or_replaced_while_it_runs_changes_nothing(
    db: Database, llm: FakeLLM, clock: FixedClock, change: str, result: ExecResult
) -> None:
    sid = await add_site(db)
    await add_version(db, sid, 2 if change == "replaced" else 0, "retired", SCRIPT)
    await seed(db, sid, 3, clock)
    before = await snapshot(db)
    stub = Stub(result)

    async def meanwhile(script: Path, **kw: Any) -> ExecResult:
        if not stub.calls:
            if change == "voided":
                await void_version(db, "acme", 1, by="me", now=clock.now())
            else:
                await activate_version(db, "acme", 2, by="me", now=clock.now())
        return await stub(script, **kw)

    out = await runtime(db, llm, clock, meanwhile)[0].run_site("acme")
    assert (out.status, out.reason, out.needs_review) == ("discarded", "version_changed", False)
    assert await snapshot(db) == before
    [run] = await rows(db, ScrapeRun)
    assert (run.status, run.reason_code) == ("voided", "version_changed")
    assert run.error is not None and "version" in run.error
    reasons = [i.reason for i in await list_open_items(db)]
    assert reasons == (["version_voided"] if change == "voided" else [])
    site = await site_row(db)
    assert site.next_run_at == clock.now() + timedelta(hours=site.scrape_interval_hours)  # seed's
    assert site.unreachable_streak == 0


@pytest.mark.parametrize(
    "change", [{"status": "needs_review"}, {"url": "https://moved.example.com/items"}]
)
@pytest.mark.parametrize("result", [ok(2), fail("script_error")], ids=["good", "failed"])
async def test_a_site_voided_or_moved_while_it_runs_gets_nothing(
    db: Database, llm: FakeLLM, clock: FixedClock, change: dict[str, str], result: ExecResult
) -> None:
    sid = await add_site(db)
    await seed(db, sid, 3, clock)
    before = await snapshot(db)
    stub = Stub(result)

    async def meanwhile(script: Path, **kw: Any) -> ExecResult:
        if not stub.calls:
            async with db.session() as s, s.begin():
                await s.execute(update(Site).where(Site.id == sid).values(**change))
        return await stub(script, **kw)

    out = await runtime(db, llm, clock, meanwhile)[0].run_site("acme")
    assert (out.status, out.reason) == ("discarded", "version_changed")
    assert await snapshot(db) == before
    [run] = await rows(db, ScrapeRun)
    assert run.status == "voided" and "site" in (run.error or "")
    assert await list_open_items(db) == []


LEAKY = "GET http://user:hunter2@example.com/ failed \x00 "


@pytest.mark.parametrize("how", ["script", "crash", "guard"])
async def test_error_texts_are_scrubbed_and_cut(
    db: Database, llm: FakeLLM, clock: FixedClock, how: str
) -> None:
    text_ = LEAKY + "x" * 5000
    source = SCRIPT
    if how == "guard":
        source = f"import a{'b' * 5000}\n" + SCRIPT
    await add_site(db, source=source)
    result: ExecResult | BaseException = ExecResult([], "script_error", text_, 1, "")
    if how == "crash":
        result = RuntimeError(text_)
    out = await runtime(db, llm, clock, Stub(result))[0].run_site("acme")
    assert out.status == "voided"
    [run] = await rows(db, ScrapeRun)
    [item] = await rows(db, ReviewItem)
    for stored in (run.error, item.detail):
        assert stored is not None and len(stored) == 2000
        assert "hunter2" not in stored and "\x00" not in stored


@pytest.mark.parametrize("case", ["disabled", "needs_review", "no_script", "no_version"])
async def test_a_stale_row_is_closed_also_when_the_site_is_not_run(
    db: Database, llm: FakeLLM, clock: FixedClock, case: str
) -> None:
    sid = await add_site(
        db,
        status=case if case in ("disabled", "needs_review") else "active",
        source=None if case == "no_script" else SCRIPT,
        versioned=case != "no_version",
    )
    async with db.session() as s, s.begin():
        s.add(ScrapeRun(site_id=sid, status="running", started_at=clock.now()))
    clock.advance(seconds=STALE_S)
    out = await runtime(db, llm, clock, Stub(ok(1)))[0].run_site("acme")
    assert out.status == "skipped"
    assert [(r.status, r.reason_code) for r in await rows(db, ScrapeRun)] == [
        ("failed", "interrupted")
    ]


# --- several runs at once: real connections that really commit -------------------------------


@pytest.fixture
async def pooled(engine: object, db_url: str) -> AsyncIterator[tuple[Database, str]]:
    """A database and a prefix for slugs; sites with the prefix are deleted, and their rows."""
    database = Database.from_settings(DbSettings(), url=db_url)
    prefix = f"t{uuid.uuid4().hex}"
    yield database, prefix
    async with database.session() as s, s.begin():
        await s.execute(delete(Site).where(Site.slug.startswith(prefix)))
    await database.dispose()


async def statuses(db: Database, site_id: int) -> list[str]:
    async with db.read() as s:
        query = select(ScrapeRun.status).where(ScrapeRun.site_id == site_id)
        return list((await s.execute(query)).scalars())


async def lock_waiters(db: Database, n: int = 1) -> None:
    """Return once `n` statements are waiting for a lock."""
    queued = text(
        "SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
        "WHERE NOT l.granted AND a.datname = current_database()"
    )
    async with asyncio.timeout(10), db.read() as s:
        while await s.scalar(queued) < n:  # noqa: ASYNC110 (Postgres gives no event)
            await asyncio.sleep(0.02)


async def test_closing_a_stale_row_waits_for_the_run_that_is_saving(
    pooled: tuple[Database, str], llm: FakeLLM, clock: FixedClock
) -> None:
    db, prefix = pooled
    slug = f"{prefix}-a"
    sid = await add_site(db, slug)
    async with db.session() as blocker:
        await blocker.execute(text("LOCK TABLE listings IN EXCLUSIVE MODE"))
        first = asyncio.create_task(runtime(db, llm, clock, Stub(ok(2)))[0].run_site(slug))
        await lock_waiters(db)
        clock.advance(seconds=STALE_S)
        second = asyncio.create_task(runtime(db, llm, clock, Stub(ok(2)))[0].run_site(slug))
        await lock_waiters(db, 2)
        await blocker.commit()
    assert [o.status for o in await asyncio.gather(first, second)] == ["succeeded"] * 2
    async with db.read() as s:
        query = select(ScrapeRun.status, ScrapeRun.reason_code).where(ScrapeRun.site_id == sid)
        assert list(await s.execute(query)) == [("succeeded", None)] * 2


async def cancel_while_blocked(db: Database, task: asyncio.Task[Any], lock: Any) -> None:
    """Cancel `task` twice while `lock`, taken by the caller, holds back what it is writing."""
    await lock_waiters(db)
    for _ in range(2):
        task.cancel()
        await asyncio.sleep(0.05)
    assert not task.done()
    await lock.commit()
    with pytest.raises(asyncio.CancelledError):
        await task


async def outcome_rows(db: Database, site_id: int) -> list[Any]:
    async with db.read() as s:
        query = select(ScrapeRun.status, ScrapeRun.reason_code)
        return list(await s.execute(query.where(ScrapeRun.site_id == site_id)))


async def test_a_cancellation_while_records_are_saved_lets_the_save_finish(
    pooled: tuple[Database, str], llm: FakeLLM, clock: FixedClock
) -> None:
    db, prefix = pooled
    sid = await add_site(db, f"{prefix}-a")
    async with db.session() as blocker:
        await blocker.execute(text("LOCK TABLE listings IN EXCLUSIVE MODE"))
        rt, _ = runtime(db, llm, clock, Stub(ok(2)))
        task = asyncio.create_task(rt.run_site(f"{prefix}-a"))
        await cancel_while_blocked(db, task, blocker)
    assert await outcome_rows(db, sid) == [("succeeded", None)]
    async with db.read() as s:
        query = select(func.count()).select_from(Listing).where(Listing.site_id == sid)
        assert await s.scalar(query) == 2


async def test_a_cancellation_while_a_run_is_voided_lets_it_finish(
    pooled: tuple[Database, str], llm: FakeLLM, clock: FixedClock
) -> None:
    db, prefix = pooled
    sid = await add_site(db, f"{prefix}-a")
    stub = Stub(fail("script_error"))
    async with db.session() as blocker:

        async def holds_the_site(script: Path, **kw: Any) -> ExecResult:
            if not stub.calls:
                await blocker.execute(select(Site.id).where(Site.id == sid).with_for_update())
            return await stub(script, **kw)

        rt, _ = runtime(db, llm, clock, holds_the_site)
        task = asyncio.create_task(rt.run_site(f"{prefix}-a"))
        await cancel_while_blocked(db, task, blocker)
    assert await outcome_rows(db, sid) == [("voided", "script_error")]
    async with db.read() as s:
        query = select(ReviewItem.status).where(ReviewItem.site_id == sid)
        assert list(await s.scalars(query)) == ["open"]


async def test_a_cancellation_while_a_failed_run_is_closed_lets_it_close(
    pooled: tuple[Database, str], llm: FakeLLM, clock: FixedClock
) -> None:
    db, prefix = pooled
    sid = await add_site(db, f"{prefix}-a")
    async with db.session() as blocker:

        async def holds_the_row(script: Path, **kw: Any) -> ExecResult:
            query = select(ScrapeRun.id).where(ScrapeRun.site_id == sid).with_for_update()
            await blocker.execute(query)
            raise ConfigError("cannot run scripts")

        rt, _ = runtime(db, llm, clock, holds_the_row)
        task = asyncio.create_task(rt.run_site(f"{prefix}-a"))
        await cancel_while_blocked(db, task, blocker)
    assert await outcome_rows(db, sid) == [("failed", "error")]


async def test_a_save_that_fails_during_a_cancellation_is_logged(
    pooled: tuple[Database, str],
    llm: FakeLLM,
    clock: FixedClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def too_long_for_its_column(raw: Any, defaults: Any, now: datetime) -> dict[str, Any]:
        return {**normalize(raw, defaults, now), "salary_min": 10**20}

    db, prefix = pooled
    sid = await add_site(db, f"{prefix}-a")
    kind = replace(LISTINGS, normalize=too_long_for_its_column)
    async with db.session() as blocker:
        await blocker.execute(text("LOCK TABLE listings IN EXCLUSIVE MODE"))
        rt, _ = runtime(db, llm, clock, Stub(ok(2)), kind=kind)
        task = asyncio.create_task(rt.run_site(f"{prefix}-a"))
        await cancel_while_blocked(db, task, blocker)
    assert await outcome_rows(db, sid) == [("failed", "cancelled")]
    [logged] = [r for r in caplog.records if getattr(r, "lynx", ("", ""))[1] == "scrape.lost_error"]
    assert logged.exc_info is not None


async def test_run_many_is_bounded_and_deduped(
    pooled: tuple[Database, str], llm: FakeLLM, clock: FixedClock
) -> None:
    db, prefix = pooled
    slugs = [f"{prefix}-{i}" for i in range(6)]
    for slug in slugs:
        await add_site(db, slug)
    stub = Stub(ok(2), delay=0.5)  # long enough to overlap even on a busy computer
    settings = S.model_copy(update={"scrape_parallel": 2})
    rt, _ = runtime(db, llm, clock, stub, settings=settings)
    outs = await rt.run_many([*slugs, *slugs[:2]], trigger="all")
    assert [(o.site_slug, o.status) for o in outs] == [(slug, "succeeded") for slug in slugs]
    assert len(stub.calls) == 6 and stub.peak == 2


async def test_one_run_that_raises_does_not_abort_the_others(
    pooled: tuple[Database, str],
    llm: FakeLLM,
    clock: FixedClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db, prefix = pooled
    bad, fine = await add_site(db, f"{prefix}-bad"), await add_site(db, f"{prefix}-fine")
    stub = Stub(ok(2))

    async def executor(script: Path, **kw: Any) -> ExecResult:
        if "-bad" in kw["site_url"]:
            raise ConfigError("cannot run scripts")
        return await stub(script, **kw)

    rt, _ = runtime(db, llm, clock, executor)
    outs = await rt.run_many([f"{prefix}-bad", f"{prefix}-fine"], trigger="due")
    assert [o.status for o in outs] == ["failed", "succeeded"]
    assert outs[0].reason is not None and "cannot run scripts" in outs[0].reason
    assert (await statuses(db, bad), await statuses(db, fine)) == (["failed"], ["succeeded"])
    assert "scrape.run_failed" in events(caplog)


async def test_a_site_never_runs_twice_at_once(
    pooled: tuple[Database, str], db_url: str, llm: FakeLLM, clock: FixedClock
) -> None:
    db, prefix = pooled
    other = Database.from_settings(DbSettings(), url=db_url)  # as another process would
    sid = await add_site(db, f"{prefix}-a")
    release = asyncio.Event()
    stub = Stub(ok(1))

    async def slow(script: Path, **kw: Any) -> ExecResult:
        await release.wait()
        return await stub(script, **kw)

    try:
        both = [
            asyncio.create_task(runtime(d, llm, clock, slow)[0].run_site(f"{prefix}-a"))
            for d in (db, other)
        ]
        async with asyncio.timeout(10):
            done, _ = await asyncio.wait(both, return_when=asyncio.FIRST_COMPLETED)
        [first] = done
        assert (first.result().status, first.result().reason) == ("skipped", "already_running")
        release.set()
        outs = await asyncio.gather(*both)
    finally:
        release.set()
        await other.dispose()
    assert sorted(o.status for o in outs) == ["skipped", "succeeded"]
    assert await statuses(db, sid) == ["succeeded"]
    assert len(stub.calls) == 1


async def test_no_connection_is_held_while_a_script_runs(
    pooled: tuple[Database, str], llm: FakeLLM, clock: FixedClock
) -> None:
    db, prefix = pooled
    await add_site(db, f"{prefix}-a")
    held: list[int] = []
    stub = Stub(ok(1))

    async def looks(script: Path, **kw: Any) -> ExecResult:
        held.append(db.engine.pool.checkedout())  # type: ignore[union-attr]
        return await stub(script, **kw)

    await runtime(db, llm, clock, looks)[0].run_site(f"{prefix}-a")
    assert held == [0]


async def test_a_cancellation_while_the_site_is_claimed_leaves_no_row_running(
    pooled: tuple[Database, str], llm: FakeLLM, clock: FixedClock
) -> None:
    db, prefix = pooled
    sid = await add_site(db, f"{prefix}-a")
    lock = func.hashtext(f"lynxlib.scripts.run:{prefix}-a")
    queued = text(
        "SELECT count(*) FROM pg_locks l JOIN pg_database d ON d.oid = l.database "
        "WHERE NOT l.granted AND d.datname = current_database()"
    )
    async with db.session() as blocker:
        await blocker.execute(select(func.pg_advisory_xact_lock(lock)))  # holds the claim back
        task = asyncio.create_task(runtime(db, llm, clock, Hangs())[0].run_site(f"{prefix}-a"))
        async with asyncio.timeout(10), db.read() as s:
            while not await s.scalar(queued):  # noqa: ASYNC110 (Postgres gives no event)
                await asyncio.sleep(0.02)
        task.cancel()
        await blocker.commit()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await statuses(db, sid) == ["failed"]


# --- versions --------------------------------------------------------------------------------


async def add_version(
    db: Database, sid: int, version: int, status: str, source: str | None
) -> None:
    async with db.session() as s, s.begin():
        s.add(
            ScraperVersion(
                site_id=sid,
                version=version,
                status=status,
                strategy="api",
                source=source,
                validation_report={"valid": 3, "samples": [1]},
            )
        )


async def states(db: Database) -> dict[int, str]:
    return {v.version: v.status for v in await list_versions(db, "acme")}


async def test_list_versions(db: Database) -> None:
    sid = await add_site(db, versioned=False)
    await add_version(db, sid, 1, "retired", SCRIPT)
    await add_version(db, sid, 2, "accepted", SCRIPT)
    found = await list_versions(db, "acme")
    assert [v.version for v in found] == [2, 1]
    assert (found[0].strategy, found[0].origin, found[0].validation) == ("api", "llm", "valid=3")
    with pytest.raises(NotFound):
        await list_versions(db, "nope")


async def test_activate_retires_the_other_and_reactivates_the_site(
    db: Database, clock: FixedClock
) -> None:
    sid = await add_site(db, status="needs_review", versioned=False)
    async with db.session() as s, s.begin():
        values = {"unreachable_streak": 4, "last_good_count": 40}
        await s.execute(update(Site).where(Site.id == sid).values(**values))
    await add_version(db, sid, 1, "retired", SCRIPT)
    await add_version(db, sid, 2, "accepted", SCRIPT)
    out = await activate_version(db, "acme", 1, by="me", now=clock.now())
    assert (out.status, out.site_status) == ("accepted", "active")
    assert await states(db) == {1: "accepted", 2: "retired"}
    site = await site_row(db)
    assert (site.status, site.unreachable_streak, site.last_good_count) == ("active", 0, None)


@pytest.mark.parametrize("case", ["no_script", "no_version", "no_site"])
async def test_activate_errors(db: Database, clock: FixedClock, case: str) -> None:
    sid = await add_site(db, status="needs_review", versioned=False)
    await add_version(db, sid, 1, "retired", None if case == "no_script" else SCRIPT)
    slug, version = ("nope" if case == "no_site" else "acme"), (9 if case == "no_version" else 1)
    with pytest.raises(Conflict if case == "no_script" else NotFound):
        await activate_version(db, slug, version, by="me", now=clock.now())
    assert (await site_row(db)).status == "needs_review" and await states(db) == {1: "retired"}


@pytest.mark.parametrize("accepted", [True, False])
async def test_void_version(db: Database, clock: FixedClock, accepted: bool) -> None:
    sid = await add_site(db, versioned=False)
    await add_version(db, sid, 1, "accepted" if accepted else "retired", SCRIPT)
    out = await void_version(db, "acme", 1, by="me", now=clock.now())
    assert await states(db) == {1: "rejected"}
    wanted = "needs_review" if accepted else "active"
    assert (out.status, out.site_status) == ("rejected", wanted)
    assert (await site_row(db)).status == wanted
    reasons = [i.reason for i in await list_open_items(db)]
    assert reasons == (["version_voided"] if accepted else [])
    with pytest.raises(NotFound):
        await void_version(db, "acme", 7, by="me", now=clock.now())
