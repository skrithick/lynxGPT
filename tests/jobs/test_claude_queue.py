"""One confirmation from an admin, one scraper from Claude, and the saved script from then on."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import SecretStr
from sqlalchemy import func, select, update

import jobs.claude_queue as queue
from fake_github import REPO, FakeGitHub
from jobs.models import Job, JobSite
from jobs.registry import BoardRow, claim_boards, sync_boards
from jobs.settings import JobSettings
from lynxlib.core.clock import FixedClock
from lynxlib.db import Database
from lynxlib.listing.source import PageSource
from lynxlib.registry.models import Site
from lynxlib.review.service import open_reviews
from lynxlib.scripts.executor import ExecResult
from lynxlib.scripts.models import ScraperVersion

NOW = datetime(2026, 12, 23, 6, tzinfo=UTC)
CLOCK = FixedClock(NOW)
SETTINGS = JobSettings(jobs_claude_repo="", github_token=SecretStr(""))
SCRIPT = """
META = {"slug": "x", "version": 1, "sdk": 1, "strategy": "api", "allowed_domains": ["x.com"]}


def scrape(ctx):
    return []
"""
JOB = {"title": "Engineer", "url": "https://a.com/1", "location": "Pune", "description": "Text"}


async def sites(db: Database, *slugs: str, state: str = "waiting") -> None:
    await sync_boards(db, [BoardRow(s, s.upper(), f"https://{s}.com") for s in slugs])
    async with db.session() as s, s.begin():
        approved = "approved" if state == "approved" else None
        await s.execute(update(JobSite).values(claude_state=approved, note="html: x"))
        if not approved:
            ids = list(await s.scalars(select(JobSite.site_id)))
            await open_reviews(s, [(i, "unreadable", "html: x") for i in ids], NOW)


@pytest.fixture
def hub(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    """GitHub, with a browser that sees nothing and scripts that find what their last line says."""

    async def run(source: str, **_: Any) -> ExecResult:
        found = json.loads(source.splitlines()[-1].removeprefix("# "))
        return ExecResult(found, None, None, 1, "")

    class Pool:
        def __init__(self, _s: JobSettings) -> None: ...

        async def evidence(self, url: str) -> PageSource:
            return PageSource(url=url, html="<main>Openings</main>")

        async def aclose(self) -> None: ...

    monkeypatch.setattr(queue, "run_source", run)
    monkeypatch.setattr(queue, "BrowserPool", Pool)
    return FakeGitHub()


def script(*found: dict[str, Any]) -> str:
    return f"{SCRIPT}# {json.dumps(found)}\n"


async def tick(
    db: Database, hub: FakeGitHub, *, auto: bool = True, clock: FixedClock = CLOCK
) -> queue.ClaudeSummary:
    settings = JobSettings(
        jobs_claude_repo=REPO, github_token=SecretStr("secret"), jobs_claude_auto_accept=auto
    )
    return await queue.ask_and_collect(db, settings, clock, http=hub.http())


async def test_nothing_goes_to_claude_without_a_yes(db: Database, hub: FakeGitHub) -> None:
    await sites(db, "a")
    assert await tick(db, hub) == queue.ClaudeSummary()
    assert hub.issues == {}


async def test_an_approved_site_gets_a_scraper_that_runs_from_then_on(
    db: Database, hub: FakeGitHub
) -> None:
    await sites(db, "a", "b")
    assert await queue.approve(db, ["a", "unknown"], CLOCK) == 1
    assert (await tick(db, hub)).asked == ["a"]
    [request] = hub.files.values()
    for part in ("html: x", "Openings", "scrapers/a.py", "jobs in India", "https://a.com"):
        assert part in request
    assert await tick(db, hub) == queue.ClaudeSummary()  # still at work, and asked only once
    pull = hub.pull(1, "scrapers/a.py", script(JOB))
    assert (await tick(db, hub)).written == ["a"]
    assert (hub.issues[1]["state"], bool(hub.pulls[pull]["merged_at"])) == ("closed", True)
    assert await tick(db, hub) == queue.ClaudeSummary()
    page = await queue.list_sites(db, "done")
    assert [i["slug"] for i in page["items"]] == ["a"]
    assert page["counts"] == {"waiting": 1, "approved": 0, "failed": 0, "done": 1}
    [board] = await claim_boards(db, NOW, 1, ["a"])
    assert board.script is not None
    assert json.dumps([JOB]) in board.script
    assert board.method == "script"
    async with db.read() as s:
        assert await s.scalar(select(func.count()).select_from(Job)) == 1


async def test_in_review_only_a_merged_scraper_goes_live(db: Database, hub: FakeGitHub) -> None:
    await sites(db, "a", state="approved")
    await tick(db, hub, auto=False)
    pull = hub.pull(1, "scrapers/a.py", script(JOB))
    late = FixedClock(NOW + timedelta(days=9))  # a person may take their time
    assert await tick(db, hub, auto=False, clock=late) == queue.ClaudeSummary()
    hub.merge(pull)
    assert (await tick(db, hub, auto=False)).written == ["a"]


async def test_claude_tests_each_commit_on_the_real_site_until_it_works(
    db: Database, hub: FakeGitHub
) -> None:
    await sites(db, "a", state="approved")
    await tick(db, hub)
    [request] = hub.files.values()
    assert "results/ISSUE/SHA.md" in request
    assert "you can't run the script." not in request
    pull = hub.pull(1, "scrapers/a.py", script({**JOB, "location": "Berlin, Germany"}))
    assert await tick(db, hub) == queue.ClaudeSummary()
    report = hub.files[f"results/1/c{pull}.md"]
    assert report.startswith("NOT YET")
    for part in ("no job in India", "Berlin, Germany", "of 1: title 1", "posted_date 0"):
        assert part in report
    stored = dict(hub.files)
    assert await tick(db, hub) == queue.ClaudeSummary()  # the same commit is not run again
    assert hub.files == stored
    assert (hub.issues[1]["state"], hub.pulls[pull]["state"]) == ("open", "open")
    empty = hub.push(pull, "scrapers/a.py", script({**JOB, "description": ""}))
    await tick(db, hub)
    assert "has a description" in hub.files[f"results/1/{empty}.md"]
    good = hub.push(pull, "scrapers/a.py", script(JOB))
    assert (await tick(db, hub)).written == ["a"]
    assert hub.files[f"results/1/{good}.md"].startswith("WORKS")
    assert (hub.issues[1]["state"], bool(hub.pulls[pull]["merged_at"])) == ("closed", True)


async def test_testing_ends(db: Database, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(queue, "MAX_TRIES", 2)
    await sites(db, "a", "b", state="approved")
    await tick(db, hub)
    bad = script({**JOB, "location": "Berlin, Germany"})
    first, second = (hub.pull(n, f"scrapers/{s}.py", bad) for n, s in ((1, "a"), (2, "b")))
    assert await tick(db, hub) == queue.ClaudeSummary()
    hub.push(first, "scrapers/a.py", bad)
    assert "no job in India" in (await tick(db, hub)).failed["a"]
    late = await tick(db, hub, clock=FixedClock(NOW + timedelta(hours=6)))
    assert "after 1 tries" in late.failed["b"]
    assert [hub.pulls[n]["state"] for n in (first, second)] == ["closed", "closed"]


async def test_a_bad_merged_scraper_is_sent_back_once_with_what_is_wrong(
    db: Database, hub: FakeGitHub
) -> None:
    await sites(db, "a", state="approved")
    await tick(db, hub, auto=False)
    bad = script({**JOB, "location": "Berlin, Germany"})
    first = hub.pull(1, "scrapers/a.py", bad)
    hub.merge(first)
    assert await tick(db, hub, auto=False) == queue.ClaudeSummary()
    assert (hub.issues[1]["state"], hub.pulls[first]["state"]) == ("closed", "closed")
    assert "no job in India" in hub.comments[1][0]
    assert "no job in India" in list(hub.files.values())[-1]
    second = hub.pull(3, "scrapers/a.py", bad)
    hub.merge(second)
    assert "no job in India" in (await tick(db, hub, auto=False)).failed["a"]
    assert (hub.issues[3]["state"], hub.pulls[second]["state"]) == ("closed", "closed")
    [failed] = (await queue.list_sites(db, "failed"))["items"]
    assert (failed["slug"], failed["reason"]) == ("a", "html: x")
    assert "no job in India" in failed["note"]
    assert await queue.approve(db, None, CLOCK) == 0  # not with "send all"
    assert await queue.approve(db, ["a"], CLOCK) == 1  # but by name it can be
    assert (await tick(db, hub)).asked == ["a"]  # a new request, not the old answer


async def test_claude_may_say_no_or_nothing(db: Database, hub: FakeGitHub) -> None:
    await sites(db, "a", "b", state="approved")
    await tick(db, hub)
    hub.issues[1]["state"] = "closed"
    hub.comments[1] = ["Needs a sign-in"]
    assert (await tick(db, hub)).failed == {"a": "Needs a sign-in"}
    late = await tick(db, hub, clock=FixedClock(NOW + timedelta(days=1)))
    assert "24 hours" in late.failed["b"]
    assert hub.issues[2]["state"] == "closed"


async def test_only_a_few_requests_are_open_at_a_time(db: Database, hub: FakeGitHub) -> None:
    await sites(db, "a", "b", "c", "d", state="approved")
    assert (await tick(db, hub)).asked == ["a", "b", "c"]
    assert (await tick(db, hub)).asked == []
    hub.pull(1, "scrapers/a.py", script(JOB))
    assert (await tick(db, hub)).asked == ["d"]


async def test_github_being_away_leaves_the_sites_approved(db: Database, hub: FakeGitHub) -> None:
    await sites(db, "a", state="approved")
    done = await queue.ask_and_collect(db, SETTINGS, CLOCK)
    assert done == queue.ClaudeSummary(stopped_by="claude_unconfigured")
    hub.down = 401
    assert (await tick(db, hub)).stopped_by == "handoff"
    assert (await queue.list_sites(db, "approved"))["total"] == 1


async def test_a_second_scraper_replaces_the_first(db: Database, hub: FakeGitHub) -> None:
    for title in ("Engineer", "Analyst"):
        await sites(db, "a", state="approved")
        await tick(db, hub)
        hub.pull(max(hub.issues), "scrapers/a.py", script({**JOB, "title": title}))
        assert (await tick(db, hub)).written == ["a"]
    async with db.read() as s:
        rows = await s.execute(
            select(ScraperVersion.version, ScraperVersion.status).order_by("version")
        )
        assert [tuple(r) for r in rows] == [(1, "retired"), (2, "accepted")]


async def test_a_dismissed_site_is_not_tried_again(db: Database) -> None:
    await sites(db, "a")
    assert await queue.dismiss(db, ["a"], CLOCK) == 1
    assert await claim_boards(db, NOW, 10) == []
    async with db.read() as s:
        assert await s.scalar(select(Site.status)) == "disabled"
