"""Crawls: whole ones of the loopback sites, and what the Crawler decides, with stubs for the
browser and the exploration and the real script executor."""

from __future__ import annotations

import asyncio
import dataclasses
import os
import subprocess
import sys
import tempfile
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from agent_site import AgentSite, serve
from example import LISTINGS, Listing
from script_site import descendants, wait_gone
from sqlalchemy import delete, select, text, update
from test_scripts_browser import missing_browser

from lynxlib.agent import checks, pipeline
from lynxlib.agent.checks import CheckReport
from lynxlib.agent.explore import ExploreResult
from lynxlib.agent.findings import Findings
from lynxlib.agent.models import CrawlRun
from lynxlib.agent.pagination import PaginationCheck
from lynxlib.agent.pipeline import Crawler
from lynxlib.agent.session import Fetched
from lynxlib.agent.task import Field, ScrapeTask
from lynxlib.core.clock import FixedClock
from lynxlib.core.errors import LLMDisabledError, LLMQuotaError
from lynxlib.db import Database, DbSettings
from lynxlib.deps import Settings
from lynxlib.llm.fake import FakeLLM, tool_call
from lynxlib.registry.models import Site
from lynxlib.review.models import ReviewItem
from lynxlib.review.service import open_review
from lynxlib.scripts.models import ScrapeRun, ScraperVersion
from lynxlib.scripts.runtime import ScrapeRuntime

_MISSING = missing_browser()
needs_browser = pytest.mark.skipif(bool(_MISSING), reason=str(_MISSING))

SETTINGS = Settings(
    _env_file=None,
    sdk_private_hosts=["127.0.0.1", "localhost"],
    sdk_request_delay_s=0,
    scrape_retry_delay_s=0,
    crawl_fill_wait_s=3,
)
TASK = ScrapeTask("listing", "listings", (Field("location", ("place",)),), ("title",), ("url",))
PASS = {"pass": True, "issues": []}
HOME = "http://localhost:1/"


def script(n: int) -> str:
    """One that fetches nothing and returns `n` records; api + next_link has no template."""
    return (
        "```python\nfrom lynxlib.scripts import Context\n\n"
        'META = {"slug": "x", "version": 1, "sdk": 1, "strategy": "api",'
        ' "allowed_domains": ["localhost"]}\n\n\n'
        "def scrape(ctx: Context) -> list[dict]:\n"
        '    return [{"title": f"Item {i}", "url": f"http://localhost/items/{i}"}'
        f" for i in range({n})]\n```"
    )


def findings(**over: Any) -> Findings:
    data: dict[str, Any] = {
        "strategy": "api",
        "listing_url": HOME,
        "allowed_domains": ["localhost"],
        "api": {"endpoint": HOME + "api", "title_key": "t", "url_key": "u"},
        "pagination": {"kind": "next_link", "next_selector": "a.next", "verified": True},
        "sample": "a \x00 lone \ud800 surrogate",
        **over,
    }
    return Findings.model_validate(data)


class StubSession:
    def __init__(self) -> None:
        self.allowed_hosts = ["localhost"]
        self.closed = False

    async def fetch(self, url: str) -> Fetched:
        return Fetched(200, "")

    async def close(self) -> None:
        self.closed = True


def preflight_of(block: str | None = None, *, escalated: bool = False) -> Any:
    async def run(*_args: Any, **_kwargs: Any) -> Any:
        result = SimpleNamespace(ok=block is None, block_reason=block, escalated=escalated)
        return result, None if block else StubSession()

    return run


def explore_of(
    stop: str | None = None, *, before: Any = None, found: Findings | None = None
) -> Any:
    async def run(*_args: Any, **_kwargs: Any) -> ExploreResult:
        if before:
            await before()
        return ExploreResult(found or findings(), stop, 3, 120, 40)

    return run


def crawler(db: Database, llm: FakeLLM, clock: FixedClock | None = None, **kw: Any) -> Crawler:
    kw.setdefault("preflight", preflight_of())
    kw.setdefault("explore", explore_of())
    settings = kw.pop("settings", SETTINGS)
    return Crawler(db, llm, clock or FixedClock(), LISTINGS, TASK, settings, **kw)


def fake(*replies: Any) -> FakeLLM:
    return FakeLLM(replies, settings=SETTINGS)


@pytest.fixture
def no_link_check(monkeypatch: pytest.MonkeyPatch) -> None:
    async def links(*_args: Any) -> CheckReport:
        return CheckReport(True)

    monkeypatch.setattr(checks, "check_links", links)


async def add_site(db: Database, slug: str = "acme", url: str = HOME, **values: Any) -> int:
    async with db.session() as s, s.begin():
        site = Site(slug=slug, name=slug.title(), url=url, **values)
        s.add(site)
        await s.flush()
        return site.id


async def rows(db: Database, model: Any, **where: Any) -> list[Any]:
    async with db.read() as s:
        query = select(model).filter_by(**where).order_by(model.id)
        return list((await s.execute(query)).scalars())


async def state(db: Database) -> tuple[Any, ...]:
    """What an accepted script changes: versions, records, runs and the site."""
    [site] = await rows(db, Site)
    return (
        [(v.version, v.status) for v in await rows(db, ScraperVersion)],
        [(r.id, r.is_active, r.miss_count) for r in await rows(db, Listing)],
        len(await rows(db, ScrapeRun)),
        (site.status, site.url, site.last_good_count, site.next_run_at),
    )


# --- whole crawls --------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def loopback() -> Iterator[AgentSite]:
    with serve() as running:
        yield running


@pytest.mark.browser
@needs_browser
@pytest.mark.parametrize(
    ("path", "record", "count"),
    [
        ("/api/", None, 23),
        ("/cards/", None, 23),
        ("/loadmore/", {"pagination_kind": "load_more", "load_more_selector": "#more"}, 23),
        ("/scroll/", {"pagination_kind": "infinite_scroll"}, 23),
        ("/frame/", {"pagination_kind": "none"}, 10),
    ],
)
async def test_a_site_is_explored_and_its_script_accepted_and_scheduled(
    db: Database, loopback: AgentSite, path: str, record: dict[str, Any] | None, count: int
) -> None:
    await add_site(db, url=loopback.url + path)
    calls = [tool_call("find_cards")]
    calls += [tool_call("record_findings", **record)] if record else []
    llm = fake(*calls, tool_call("verify_pagination"), tool_call("finish"), PASS)
    clock = FixedClock()
    out = await Crawler(db, llm, clock, LISTINGS, TASK, SETTINGS).crawl_site("acme")
    [run] = await rows(db, CrawlRun)
    assert (out.status, out.version) == ("accepted", 1), (run.error, run.findings)
    [version] = await rows(db, ScraperVersion)
    assert (version.status, version.origin) == ("accepted", "template")
    assert len(await rows(db, Listing)) == count
    [site] = await rows(db, Site)
    assert (site.status, site.last_good_count) == ("active", count)
    assert site.next_run_at is not None and site.next_run_at > clock.now()
    [scrape] = await rows(db, ScrapeRun)
    assert (scrape.trigger, scrape.status, scrape.added) == ("crawl", "succeeded", count)
    assert (run.status, run.scraper_version_id, run.steps) == (
        "succeeded", version.id, len(llm.calls) - 1,
    )  # fmt: skip
    assert all(r.embedding is None for r in await rows(db, Listing))

    scheduled = ScrapeRuntime(db, llm, clock, LISTINGS, SETTINGS)
    again = await scheduled.run_site("acme")
    assert again.status == "succeeded" and again.sync is not None
    assert (again.sync.unchanged, again.sync.added) == (count, 0)


# --- versions and accepting ----------------------------------------------------------------------


async def test_a_failing_template_and_script_are_stored_and_the_repair_accepted(
    db: Database, no_link_check: None
) -> None:
    await add_site(db, status="needs_review", last_good_count=50)
    async with db.session() as s, s.begin():
        [sid] = (await s.execute(select(Site.id))).scalars()
        await open_review(s, sid, "old", None, FixedClock().now())
    # offset paging has a template; its endpoint answers nothing
    pages = {"kind": "offset_param", "param": "o", "verified": True}
    llm = fake(script(0), script(5), PASS)
    out = await crawler(db, llm, explore=explore_of(found=findings(pagination=pages))).crawl_site(
        "acme"
    )
    assert (out.status, out.version) == ("accepted", 3)
    versions = await rows(db, ScraperVersion)
    assert [(v.version, v.status, v.origin) for v in versions] == [
        (1, "rejected", "template"),
        (2, "rejected", "llm"),
        (3, "accepted", "llm"),
    ]
    assert all(v.source and v.validation_report["stage"] != "passed" for v in versions[:2])
    assert "# Previous script" in llm.calls[1].messages[1].content
    [site] = await rows(db, Site)
    assert (site.status, site.last_good_count) == ("active", 5)
    assert [i.status for i in await rows(db, ReviewItem)] == ["resolved"]
    [run] = await rows(db, CrawlRun)
    assert (run.status, run.attempts, run.input_tokens) == ("succeeded", 2, 120)
    assert run.findings["sample"] == "a  lone \ufffd surrogate"

    # in review again, a site that really shrank is accepted and the old version retired
    async with db.session() as s, s.begin():
        await s.execute(update(Site).values(status="needs_review"))
    out = await crawler(db, fake(script(1), PASS)).crawl_site("acme")
    assert (out.status, out.version) == ("accepted", 4)
    assert [v.status for v in await rows(db, ScraperVersion)][2:] == ["retired", "accepted"]
    [site] = await rows(db, Site)
    assert site.last_good_count == 1


async def test_a_failure_while_accepting_changes_nothing(
    db: Database, no_link_check: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await add_site(db)
    assert (await crawler(db, fake(script(5), PASS)).crawl_site("acme")).status == "accepted"
    before = await state(db)

    async def broken(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(pipeline, "resolve_review", broken)
    with pytest.raises(RuntimeError, match="boom"):
        await crawler(db, fake(script(4), PASS)).crawl_site("acme")
    assert await state(db) == before
    run = (await rows(db, CrawlRun))[-1]
    assert (run.status, run.reason_code) == ("failed", "error")


@pytest.mark.parametrize(
    ("values", "reason"),
    [({"status": "disabled"}, "site_disabled"), ({"url": HOME + "new"}, "url_changed")],
)
@pytest.mark.parametrize("stop", [None, "no_listings"])
async def test_a_site_changed_while_it_was_crawled_is_left_alone(
    db: Database, no_link_check: None, values: dict[str, str], reason: str, stop: str | None
) -> None:
    await add_site(db)

    async def change() -> None:
        async with db.session() as s, s.begin():
            await s.execute(update(Site).values(**values))

    llm = fake() if stop else fake(script(5), PASS)
    out = await crawler(db, llm, explore=explore_of(stop, before=change)).crawl_site("acme")
    assert (out.status, out.reason) == ("failed", reason)
    versions, records, runs, site = await state(db)
    assert (versions, records, runs) == ([], [], 0)
    assert site[0] == values.get("status", "pending")
    assert await rows(db, ReviewItem) == []


# --- what stops a crawl --------------------------------------------------------------------------


@pytest.mark.parametrize("where", ["explore", "write", "verdict", "disabled"])
async def test_an_outage_leaves_the_site_as_it_was(
    db: Database, no_link_check: None, where: str
) -> None:
    await add_site(db, status="active")
    replies = {
        "explore": [],
        "write": [LLMQuotaError("out of quota")],
        "verdict": [script(3), LLMQuotaError("out of quota")],
        "disabled": [LLMDisabledError("off")],
    }[where]
    explore = explore_of("llm_unavailable" if where == "explore" else None)
    out = await crawler(db, fake(*replies), explore=explore).crawl_site("acme")
    assert (out.status, out.reason) == ("failed", "llm_unavailable")
    [site] = await rows(db, Site)
    assert site.status == "active"
    assert await rows(db, ReviewItem) == [] and await rows(db, ScraperVersion) == []
    [run] = await rows(db, CrawlRun)
    assert (run.status, run.reason_code) == ("failed", "llm_unavailable")


async def test_three_bad_answers_send_the_site_to_review(db: Database, no_link_check: None) -> None:
    await add_site(db)
    llm = fake("I cannot.", script(0), script(3), "not json")
    out = await crawler(db, llm, preflight=preflight_of(escalated=True)).crawl_site("acme")
    assert (out.status, out.reason, out.version) == ("needs_review", "validation_failed", None)
    versions = await rows(db, ScraperVersion)
    assert [v.validation_report["stage"] for v in versions] == ["guard", "checks", "verdict"]
    [site] = await rows(db, Site)
    assert (site.status, site.browser_mode) == ("needs_review", "headed")
    assert [i.reason_code for i in await rows(db, ReviewItem)] == ["validation_failed"]
    [run] = await rows(db, CrawlRun)
    assert (run.status, run.attempts) == ("needs_review", 3)
    assert "unreadable verdict" in run.error


@pytest.mark.parametrize(
    ("block", "stop", "reason"),
    [
        ("http_403", None, "blocked"),
        ("captcha", None, "captcha"),
        (None, "stalled", "stalled"),
        (None, "budget_exhausted", "budget_exhausted"),
    ],
)
async def test_a_site_that_gives_no_findings_goes_to_review_without_a_script(
    db: Database, block: str | None, stop: str | None, reason: str
) -> None:
    await add_site(db)
    llm = fake()
    out = await crawler(
        db, llm, preflight=preflight_of(block), explore=explore_of(stop)
    ).crawl_site("acme")
    assert (out.status, out.reason) == ("needs_review", reason)
    assert llm.calls == []


@pytest.mark.parametrize("verified", [True, False])
async def test_a_recipe_is_used_only_when_its_pagination_checks_out(
    db: Database, no_link_check: None, monkeypatch: pytest.MonkeyPatch, verified: bool
) -> None:
    await add_site(db)
    hosts: list[list[str]] = []

    async def check(session: StubSession, _f: Findings) -> PaginationCheck:
        hosts.append(list(session.allowed_hosts))
        return PaginationCheck(verified, "evidence", 10, "sample")

    async def explore(session: StubSession, *_args: Any, **_kwargs: Any) -> ExploreResult:
        hosts.append(list(session.allowed_hosts))
        return ExploreResult(findings(), "stalled", 1, 1, 1)

    monkeypatch.setattr(pipeline, "check_pagination", check)
    recipe = findings(allowed_domains=["localhost", "api.localhost"])
    task = dataclasses.replace(TASK, recipe=lambda _url: recipe.model_copy(deep=True))
    llm = fake(script(11), PASS) if verified else fake()  # more than one page
    crawl = Crawler(
        db, llm, FixedClock(), LISTINGS, task, SETTINGS, explore=explore, preflight=preflight_of()
    )
    out = await crawl.crawl_site("acme")
    both = ["localhost", "api.localhost"]
    if verified:
        assert (out.status, hosts) == ("accepted", [both])
    else:  # explored as if the recipe was never tried
        assert (out.reason, hosts) == ("stalled", [both, ["localhost"]])


async def test_which_sites_are_crawled(db: Database, no_link_check: None) -> None:
    clock = FixedClock()
    await add_site(db, "off", status="disabled")
    stuck = await add_site(db, "stuck")
    busy = await add_site(db, "busy")
    long_ago = clock.now() - timedelta(seconds=SETTINGS.crawl_timeout_s + 3600)
    async with db.session() as s, s.begin():
        s.add(CrawlRun(site_id=stuck, started_at=long_ago))
        s.add(CrawlRun(site_id=busy, started_at=clock.now()))
    llm = fake(script(2), PASS)
    outs = await crawler(db, llm, clock).crawl_pending()
    assert [(o.slug, o.status, o.reason) for o in outs] == [
        ("busy", "skipped", "already_running"),
        ("stuck", "accepted", None),
    ]
    assert [r.reason_code for r in await rows(db, CrawlRun, site_id=stuck)] == [
        "interrupted", None,
    ]  # fmt: skip
    out = await crawler(db, fake(), clock).crawl_site("off")
    assert (out.status, out.reason) == ("skipped", "site_disabled")
    out = await crawler(db, fake(), clock).crawl_site("nowhere")
    assert (out.status, out.reason) == ("failed", "not_found")
    llm.enabled = False
    with pytest.raises(LLMDisabledError):
        await crawler(db, llm, clock).crawl_site("stuck")


@pytest.mark.parametrize("new_script", ["finds nothing", "finds far less"])
async def test_a_working_script_survives_a_new_crawl_that_does_worse(
    db: Database, no_link_check: None, new_script: str
) -> None:
    await add_site(db)
    assert (await crawler(db, fake(script(9), PASS)).crawl_site("acme")).status == "accepted"
    before = await state(db)
    async with db.session() as s, s.begin():
        await s.execute(update(Site).values(browser_mode="headless"))
    if new_script == "finds nothing":
        llm, reason = fake(script(0), script(0), script(0)), "validation_failed"
    else:
        llm, reason = fake(script(4), PASS), "count_drop"
    out = await crawler(db, llm, preflight=preflight_of(escalated=True)).crawl_site("acme")
    assert (out.status, out.reason) == ("needs_review", reason)
    after = await state(db)
    assert [v for v in after[0] if v[1] != "rejected"] == before[0]
    assert after[1:] == before[1:]
    [site] = await rows(db, Site)
    assert (site.status, site.browser_mode) == ("active", "headless")
    assert [(i.status, i.reason_code) for i in await rows(db, ReviewItem)] == [("open", reason)]


async def test_pending_crawls_side_by_side_do_not_crawl_a_site_twice(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    await add_site(db)
    crawl = crawler(db, fake())
    claim = crawl._claim

    async def overtaken(slug: str, only_pending: bool) -> Any:
        async with db.session() as s, s.begin():  # another run has dealt with it meanwhile
            await s.execute(update(Site).values(status="active"))
        return await claim(slug, only_pending)

    monkeypatch.setattr(crawl, "_claim", overtaken)
    [out] = await crawl.crawl_pending()
    assert (out.status, out.reason) == ("skipped", "site_active")
    assert await rows(db, CrawlRun) == []


@pytest.mark.parametrize(("steps", "put_back"), [(3, False), (0, False), (3, True)])
async def test_a_pending_site_that_keeps_failing_goes_to_review(
    db: Database, steps: int, put_back: bool
) -> None:
    clock = FixedClock()
    sid = await add_site(db, updated_at=clock.now() + timedelta(hours=put_back))
    async with db.session() as s, s.begin():
        for reason in ("error", "llm_unavailable", "llm_unavailable"):
            s.add(
                CrawlRun(
                    site_id=sid,
                    status="failed",
                    reason_code=reason,
                    steps=steps,
                    started_at=clock.now(),
                )
            )
    out = await crawler(db, fake(), explore=explore_of("stalled")).crawl_site("acme")
    # with no answered call it was an outage, which says nothing about the site; and one that a
    # person has put back since gets new tries
    given_up = steps > 0 and not put_back
    assert out.reason == ("repeated_failures" if given_up else "stalled")
    assert len(await rows(db, CrawlRun)) == (3 if given_up else 4)
    assert (await rows(db, Site))[0].status == "needs_review"


async def hang() -> None:
    await asyncio.Event().wait()


async def test_a_crawl_that_takes_too_long_ends(db: Database) -> None:
    await add_site(db)
    settings = SETTINGS.model_copy(update={"crawl_timeout_s": 0.2})
    out = await crawler(db, fake(), settings=settings, explore=explore_of(before=hang)).crawl_site(
        "acme"
    )
    assert (out.status, out.reason) == ("needs_review", "timeout")
    [site] = await rows(db, Site)
    assert site.status == "needs_review"
    [run] = await rows(db, CrawlRun)
    assert (run.status, run.reason_code) == ("needs_review", "timeout")


@pytest.mark.browser
@needs_browser
async def test_a_cancelled_crawl_leaves_no_row_browser_or_folder(
    db: Database, loopback: AgentSite, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    await add_site(db, url=f"{loopback.url}/cards/")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    before = set(await asyncio.to_thread(descendants, os.getpid()))
    exploring = asyncio.Event()

    async def wait() -> None:
        exploring.set()
        await hang()

    crawl = Crawler(
        db, fake(), FixedClock(), LISTINGS, TASK, SETTINGS, explore=explore_of(before=wait)
    )
    task = asyncio.create_task(crawl.crawl_site("acme"))
    async with asyncio.timeout(60):
        await exploring.wait()
    started = set(await asyncio.to_thread(descendants, os.getpid())) - before
    assert started and list(tmp_path.iterdir())  # noqa: ASYNC240 - a test's folder
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    [run] = await rows(db, CrawlRun)
    assert (run.status, run.reason_code) == ("failed", "cancelled")
    assert await asyncio.to_thread(wait_gone, list(started)) == []
    assert list(tmp_path.iterdir()) == []  # noqa: ASYNC240

    # and the site can be crawled again
    out = await crawler(db, fake(), explore=explore_of("stalled")).crawl_site("acme")
    assert out.reason == "stalled"


# --- several at once: real connections that really commit ----------------------------------------


@pytest.fixture
async def pooled(engine: object, db_url: str) -> AsyncIterator[tuple[Database, str]]:
    database = Database.from_settings(DbSettings(), url=db_url)
    slug = f"t{uuid.uuid4().hex}"
    yield database, slug
    async with database.session() as s, s.begin():
        await s.execute(delete(Site).where(Site.slug == slug))
    await database.dispose()


async def test_of_two_crawls_of_a_site_one_runs(
    pooled: tuple[Database, str], no_link_check: None
) -> None:
    db, slug = pooled
    await add_site(db, slug)
    release = asyncio.Event()
    explore = explore_of(before=release.wait)
    crawls = [
        asyncio.create_task(crawler(db, fake(script(2), PASS), explore=explore).crawl_site(slug))
        for _ in range(2)
    ]
    async with asyncio.timeout(60):
        done, _ = await asyncio.wait(crawls, return_when=asyncio.FIRST_COMPLETED)
    assert [(t.result().status, t.result().reason) for t in done] == [
        ("skipped", "already_running")
    ]
    release.set()
    assert sorted(o.status for o in await asyncio.gather(*crawls)) == ["accepted", "skipped"]


async def test_a_cancellation_while_accepting_lets_it_finish(
    pooled: tuple[Database, str], no_link_check: None
) -> None:
    db, slug = pooled
    sid = await add_site(db, slug)
    queued = text(
        "SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
        "WHERE NOT l.granted AND a.datname = current_database()"
    )
    async with db.session() as blocker:
        await blocker.execute(text("LOCK TABLE listings IN EXCLUSIVE MODE"))
        task = asyncio.create_task(crawler(db, fake(script(2), PASS)).crawl_site(slug))
        async with asyncio.timeout(60), db.read() as s:
            while not await s.scalar(queued):  # noqa: ASYNC110 (Postgres gives no event)
                await asyncio.sleep(0.02)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0.05)
        assert not task.done()
        await blocker.commit()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert [r.status for r in await rows(db, CrawlRun, site_id=sid)] == ["succeeded"]
    assert [r.status for r in await rows(db, ScrapeRun, site_id=sid)] == ["succeeded"]


def test_importing_the_crawler_loads_no_browser() -> None:
    code = "import sys, lynxlib.agent.pipeline; sys.exit('playwright' in sys.modules)"
    subprocess.run([sys.executable, "-c", code], check=True)
