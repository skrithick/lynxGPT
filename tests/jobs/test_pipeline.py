"""Which tier reads a board, when a listing is trusted, and a whole run into Postgres."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

import jobs.pipeline as pipeline
import jobs.worker as worker
from jobs.adapters._board import detail_budget
from jobs.claude_queue import list_sites
from jobs.extract import FoundPlatform
from jobs.formatter import FormatResult, count_waiting
from jobs.listing import Listing
from jobs.models import Job, JobText
from jobs.pipeline import Tools, read_board, scrape
from jobs.registry import BoardRow, sync_boards
from jobs.settings import JobSettings
from jobs.store import BoardResult, BoardState
from lynxlib.core.clock import FixedClock
from lynxlib.db import Base, Database, DbSettings
from lynxlib.deps import Settings
from lynxlib.fetch import BlockedError, HttpError
from lynxlib.listing.reader import NoListing
from lynxlib.scripts.models import ScrapeRun

NOW = datetime(2026, 12, 23, 6, tzinfo=UTC)
SETTINGS = JobSettings(jobs_boards_parallel=4)
Tier = Callable[[], Listing]


def listing(count: int, title: str = "Engineer", **kw: Any) -> Listing:
    return Listing(
        [
            {"title": f"{title} {n}", "url": f"https://x.com/{n}", "location": "Pune", "ats_id": n}
            for n in range(count)
        ],
        **kw,
    )


def fails(exc: Exception) -> Tier:
    def tier() -> Listing:
        raise exc

    return tier


@pytest.fixture
def tiers(monkeypatch: pytest.MonkeyPatch) -> dict[str, Tier]:
    """The tiers' answers by name; `calls` in the tests is the order they were asked in."""
    answers: dict[str, Tier] = {
        name: fails(NoListing("no listing found")) for name in ("script", "html", "browser", "api")
    }
    calls.clear()

    def stub(name: str) -> Callable[..., Awaitable[Listing]]:
        async def run(*_a: object, **_k: object) -> Listing:
            calls.append(name)
            return answers[name]()

        return run

    class Pool:
        def __init__(self, _s: JobSettings) -> None:
            self.read = stub("browser")

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(pipeline, "run_script", stub("script"))
    monkeypatch.setattr(pipeline, "read_html", stub("html"))
    monkeypatch.setattr(pipeline, "BrowserPool", Pool)
    api = SimpleNamespace(fetch=stub("api"))
    monkeypatch.setattr(pipeline, "adapters", lambda: {"lever": api})
    return answers


calls: list[str] = []


async def read(board: BoardState) -> pipeline.BoardResult:
    pool = pipeline.BrowserPool(SETTINGS)
    tools = Tools(SETTINGS, cast(Any, None), pool, FixedClock(NOW))
    return await read_board(board, set(), tools)


def site(**kw: Any) -> BoardState:
    return BoardState(1, "acme", "Acme", "https://acme.com/careers", **kw)


async def test_playwright_is_tried_only_when_plain_requests_fail(tiers: dict[str, Tier]) -> None:
    tiers["html"] = lambda: listing(2)
    assert (await read(site())).method == "html"
    assert calls == ["html"]
    tiers["html"] = fails(NoListing("empty"))
    tiers["browser"] = lambda: listing(2)
    done = await read(site())
    assert (done.status, done.method, len(done.jobs)) == ("ok", "browser", 2)
    assert "html: empty" in (done.reason or "")


async def test_what_worked_last_time_goes_first(tiers: dict[str, Tier]) -> None:
    tiers["browser"] = lambda: listing(1)
    await read(site(method="browser"))
    tiers["script"] = lambda: listing(1)
    await read(site(script="source"))
    assert calls == ["browser", "script"]


async def test_a_site_that_defeats_both_scrapers_is_put_up_for_claude(
    tiers: dict[str, Tier],
) -> None:
    done = await read(site())
    assert calls == ["html", "browser"]
    assert (done.status, done.needs_claude, done.method) == ("forfeited", True, None)
    assert done.board.fail_streak == 1


async def test_a_site_that_turns_visitors_away_is_not(tiers: dict[str, Tier]) -> None:
    tiers["browser"] = fails(BlockedError("HTTP 403", 403))
    done = await read(site())
    assert (done.status, done.needs_claude) == ("blocked", False)


async def test_a_platform_found_on_the_page_takes_over(tiers: dict[str, Tier]) -> None:
    tiers["html"] = fails(FoundPlatform("lever", {"company": "acme"}))
    tiers["api"] = lambda: listing(3)
    done = await read(site())
    assert (done.method, done.board.platform, done.board.config) == (
        "api",
        "lever",
        {"company": "acme"},
    )
    assert calls == ["html", "api"]


async def test_a_wrong_lead_to_a_platform_is_dropped(tiers: dict[str, Tier]) -> None:
    tiers["html"] = fails(FoundPlatform("lever", {"company": "other"}))
    tiers["api"] = fails(HttpError("HTTP 404", 404))
    tiers["browser"] = lambda: listing(2)
    done = await read(site())
    assert (done.method, done.board.platform) == ("browser", None)


async def test_refused_job_pages_keep_the_jobs_and_remove_none(tiers: dict[str, Tier]) -> None:
    def refused() -> Listing:
        budget = detail_budget.get()
        assert budget
        budget.refused = HttpError("HTTP 405 for https://x.com/1", 405)
        return listing(2)

    tiers["api"] = refused
    done = await read(site(platform="lever"))
    assert (done.status, len(done.jobs), done.complete) == ("ok", 2, False)
    assert "job pages refused: HTTP 405" in (done.reason or "")


async def test_a_platforms_own_failure_is_not_for_claude(tiers: dict[str, Tier]) -> None:
    tiers["api"] = fails(HttpError("HTTP 500", 500))
    done = await read(site(platform="lever"))
    assert (done.status, done.needs_claude) == ("failed", False)
    assert calls == ["api"]


async def test_a_sudden_fall_is_doubted_and_believed_when_it_lasts(tiers: dict[str, Tier]) -> None:
    tiers["api"] = lambda: listing(4)
    board = site(platform="lever", last_good_count=100)
    seen = [(await read(board)).status for _ in range(3)]
    assert seen == ["failed", "failed", "ok"]
    assert board.last_good_count == 4


async def test_records_that_are_not_jobs_fail_the_tier(tiers: dict[str, Tier]) -> None:
    tiers["html"] = lambda: Listing([{"title": "", "url": "https://x.com"}] * 3)
    tiers["browser"] = lambda: listing(1)
    assert (await read(site())).method == "browser"


async def test_an_advertising_account_is_left_out(tiers: dict[str, Tier]) -> None:
    tiers["api"] = lambda: listing(30, "Urgent hiring")
    done = await read(site(platform="lever"))
    assert done.status == "failed"
    assert "clickbait" in (done.reason or "")


async def test_jobs_abroad_are_an_empty_board_and_not_a_failure(tiers: dict[str, Tier]) -> None:
    abroad = [
        {"title": "Engineer", "url": "https://x.com/1", "location": "Berlin, Germany"},
        {"title": "Join our talent community", "url": "https://x.com/2", "location": "Pune"},
        {"title": "Talent pool, India", "url": "https://x.com/3", "location": "Pune"},
    ]
    tiers["html"] = lambda: Listing(abroad)
    done = await read(site())
    assert (done.status, done.jobs) == ("ok", [])


async def test_a_run_saves_every_due_board(tiers: dict[str, Tier], db: Database) -> None:
    tiers["api"] = lambda: listing(3)
    rows = [BoardRow(f"b{n}", f"B{n}", f"https://b{n}.com", "lever") for n in range(9)]
    await sync_boards(db, [*rows, BoardRow("odd", "Odd", "https://odd.com")])
    done = await scrape(db, SETTINGS, FixedClock(NOW))
    assert dict(done.boards) == {"ok": 9, "forfeited": 1}
    assert (done.found, done.added, done.lost) == (27, 27, [])
    async with db.read() as s:
        assert await s.scalar(select(func.count()).select_from(Job)) == 27
        assert await s.scalar(select(func.count()).select_from(ScrapeRun)) == 10
    assert [i["slug"] for i in (await list_sites(db, "waiting"))["items"]] == ["odd"]
    assert not (await scrape(db, SETTINGS, FixedClock(NOW))).boards  # nothing is due any more


async def test_a_slow_group_of_servers_does_not_hold_up_the_other_sites(
    monkeypatch: pytest.MonkeyPatch, db: Database
) -> None:
    """Workday's boards come first, being the biggest, and wait until all the others are read."""
    others = asyncio.Semaphore(0)

    async def fake(board: BoardState, *_: Any) -> BoardResult:
        if board.platform == "workday":
            async with asyncio.timeout(10):
                await others.acquire()
        elif board.slug == "l4":
            for _n in range(40):
                others.release()
        return BoardResult(board, "ok", NOW, NOW, "api")

    monkeypatch.setattr("jobs.pipeline.read_board", fake)
    host = "https://c{}.wd5.myworkdayjobs.com/x"
    rows = [BoardRow(f"w{n:02}", "W", host.format(n), "workday") for n in range(40)]
    rows += [BoardRow(f"l{n}", "L", f"https://l{n}.com", "lever") for n in range(5)]
    await sync_boards(db, rows)
    done = await scrape(db, JobSettings(jobs_boards_parallel=20), FixedClock(NOW))
    assert dict(done.boards) == {"ok": 45}


async def test_a_run_can_be_limited_or_named(tiers: dict[str, Tier], db: Database) -> None:
    tiers["api"] = lambda: listing(1)
    rows = [BoardRow(f"b{n}", f"B{n}", f"https://b{n}.com", "lever") for n in range(5)]
    await sync_boards(db, rows)
    assert sum((await scrape(db, SETTINGS, FixedClock(NOW), limit=2)).boards.values()) == 2
    named = await scrape(db, SETTINGS, FixedClock(NOW), slugs=["b0", "b4"])
    assert sum(named.boards.values()) == 2


def with_text(slug: str) -> Listing:
    jobs = [
        {"title": f"Cook {n}", "url": f"https://{slug}.com/{n}", "location": "Pune", "ats_id": n}
        | {"description": f"Cooks dish {n} of {slug}. " * 20}
        for n in range(2)
    ]
    return Listing(jobs)


@pytest.fixture
async def five_boards(
    monkeypatch: pytest.MonkeyPatch, fresh_url: str, fresh: AsyncConnection
) -> AsyncIterator[Database]:
    """On a database of its own: a run saves and counts at the same time."""
    await fresh.run_sync(Base.metadata.create_all)
    db = Database.from_settings(DbSettings(_env_file=None, database_url=fresh_url))

    async def api(board: BoardState, *_: object) -> Listing:
        return with_text(board.slug)

    monkeypatch.setattr(pipeline, "_read_api", api)
    monkeypatch.setattr(pipeline, "LOOK_AGAIN_S", 0.01)
    rows = [BoardRow(f"b{n}", f"B{n}", f"https://b{n}.com", "lever") for n in range(5)]
    await sync_boards(db, rows)
    yield db
    await db.dispose()


async def test_a_run_ends_when_enough_texts_wait_for_the_model(five_boards: Database) -> None:
    full = SETTINGS.model_copy(update={"jobs_waiting_texts": 3})
    done = await scrape(five_boards, full, FixedClock(NOW))
    assert (sum(done.boards.values()), done.held) == (2, "waiting_texts")  # 2 texts, then 4
    assert not (await scrape(five_boards, full, FixedClock(NOW))).boards
    named = await scrape(five_boards, full, FixedClock(NOW), slugs=["b4"])
    assert (sum(named.boards.values()), named.held) == (1, None)


async def test_a_waiting_run_goes_on_as_texts_are_formatted(five_boards: Database) -> None:
    full = SETTINGS.model_copy(update={"jobs_waiting_texts": 3})
    most = 0

    async def model() -> None:
        nonlocal most
        while True:
            await asyncio.sleep(0.05)
            most = max(most, await count_waiting(five_boards))
            async with five_boards.session() as s, s.begin():
                await s.execute(update(JobText).values(state="done", body=""))

    formatting = asyncio.create_task(model())
    async with asyncio.timeout(20):
        done = await scrape(five_boards, full, FixedClock(NOW), wait=True)
    formatting.cancel()
    assert (sum(done.boards.values()), done.held) == (5, None)
    assert most <= 4


async def test_a_large_database_ends_even_a_waiting_run(five_boards: Database) -> None:
    small = SETTINGS.model_copy(update={"jobs_database_max_mb": 1})
    done = await scrape(five_boards, small, FixedClock(NOW), wait=True)
    assert (sum(done.boards.values()), done.held) == (0, "database_size")


async def test_the_worker_formats_in_rounds(monkeypatch: pytest.MonkeyPatch) -> None:
    """New titles are read between rounds; a round that gets nowhere is not repeated at once."""
    steps: dict[str, Callable[[], Awaitable[bool]]] = {}
    order: list[object] = []
    rounds = [FormatResult(done=9, pending=5), FormatResult(done=5), FormatResult(pending=5)]

    async def repeat(
        name: str, _s: float, step: Callable[[], Awaitable[bool]], **_: object
    ) -> None:
        steps[name] = step

    async def label_new(*_: object, **_k: object) -> SimpleNamespace:
        order.append("labels")
        return SimpleNamespace(stopped_by=None)

    async def format_pending(*_: object, limit: int, **_k: object) -> FormatResult:
        order.append(limit)
        return rounds.pop(0)

    monkeypatch.setattr(worker, "repeat", repeat)
    monkeypatch.setattr(worker, "label_new", label_new)
    monkeypatch.setattr(worker, "format_pending", format_pending)
    shared = Settings(_env_file=None, llm_enabled=True, email_enabled=False)
    deps = cast(Any, SimpleNamespace(settings=shared, db=None, llm=None, clock=FixedClock(NOW)))
    await worker.work(deps, SETTINGS)
    assert not await steps["format"]()
    assert order == ["labels", worker.FORMAT_ROUND] * 2
    assert not await steps["format"]()
    assert not rounds


async def test_each_board_is_reported_for_monitoring(
    tiers: dict[str, Tier], db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="lynx")
    tiers["api"] = lambda: listing(12)
    await sync_boards(db, [BoardRow("a", "A", "https://a.com", "lever")])
    later = [FixedClock(NOW + timedelta(days=10 * n)) for n in range(4)]
    await scrape(db, SETTINGS, later[0])
    tiers["api"] = lambda: listing(5)  # doubted twice, then believed
    for clock in later[1:]:
        await scrape(db, SETTINGS, clock)
    logged = [r.lynx for r in caplog.records if hasattr(r, "lynx")]
    lines = [fields for _, event, fields in logged if event == "source.read"]
    assert [(f["source"], f["status"], f["found"], f["before"]) for f in lines] == [
        ("a", "ok", 12, None),
        ("a", "failed", 0, 12),
        ("a", "failed", 0, 12),
        ("a", "ok", 5, 12),
    ]
    assert [f["dropped"] for f in lines] == [False, False, False, True]
    assert (lines[0]["added"], lines[0]["platform"], lines[1]["fail_streak"]) == (12, "lever", 1)
    runs = [fields for _, event, fields in logged if event == "run.done"]
    assert (runs[0]["run"], runs[0]["boards_ok"], runs[0]["added"]) == ("jobs.scrape", 1, 12)
