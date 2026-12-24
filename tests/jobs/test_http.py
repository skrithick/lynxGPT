"""The pace of the boards' hosts, and the time a board may spend on job pages.

The client itself is tested in tests/lynxlib/test_fetch_async.py.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from jobs.adapters._board import DetailBudget, detail, detail_budget
from jobs.http import CLUSTER_INTERVAL_S, CLUSTER_PAUSE_S, cluster_of, open_http
from jobs.settings import JobSettings
from lynxlib.fetch import AsyncFetcher


def client(statuses: list[int], sleeps: list[float], **kw: Any) -> AsyncFetcher:
    """Gives the statuses in turn, the last one again and again. Sleeps are recorded, not slept."""

    def reply(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(statuses.pop(0) if len(statuses) > 1 else statuses[0])

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    kw = {"sleep": sleep, "monotonic": lambda: 0.0, **kw}
    return open_http(JobSettings(), transport=httpx.MockTransport(reply), **kw)


@pytest.mark.parametrize(
    ("host", "cluster"),
    [
        ("a.wd1.myworkdayjobs.com", "wd1.myworkdayjobs.com"),
        ("wd5.myworkdaysite.com", "wd5.myworkdaysite.com"),
        ("nvidia.eightfold.ai", "eightfold.ai"),
        ("eightfold.ai.evil.com", None),
        ("www.workday.com", None),
        ("wd1.myworkdayjobs.com.evil.com", None),
    ],
)
def test_cluster_of(host: str, cluster: str | None) -> None:
    assert cluster_of(host) == cluster


async def test_workday_companies_on_the_same_servers_share_a_pace() -> None:
    sleeps: list[float] = []
    http = client([200], sleeps)
    await http.get_text("https://a.wd1.myworkdayjobs.com/x")
    await http.get_text("https://b.wd1.myworkdayjobs.com/x")
    await http.get_text("https://c.wd5.myworkdayjobs.com/x")
    assert sleeps == [CLUSTER_INTERVAL_S]


async def test_a_429_holds_back_the_other_companies_on_the_servers() -> None:
    sleeps: list[float] = []
    http = client([429, 200], sleeps)
    await http.get_text("https://a.wd1.myworkdayjobs.com/x")
    sleeps.clear()
    await http.get_text("https://b.wd1.myworkdayjobs.com/x")
    assert sum(sleeps) >= CLUSTER_PAUSE_S


async def test_a_platform_that_asks_for_a_slow_pace_gets_it() -> None:
    sleeps: list[float] = []
    http = client([200], sleeps)
    for _ in range(2):
        await http.get_text("https://api.lever.co/v0/postings/x")
    assert sleeps == [1.0]


async def test_the_client_uses_the_apps_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FETCH_USER_AGENT", "another")
    asked: list[httpx.Request] = []

    def reply(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(200)

    settings = JobSettings(jobs_user_agent="Mine/1")
    await open_http(settings, transport=httpx.MockTransport(reply)).get_text("https://a.com")
    assert asked[0].headers["User-Agent"] == "Mine/1"


@pytest.mark.parametrize("status", [403, 405, 500])
async def test_a_site_that_refuses_job_pages_is_left_alone(status: int) -> None:
    asked = 0

    def reply(_request: httpx.Request) -> httpx.Response:
        nonlocal asked
        asked += 1
        return httpx.Response(200 if asked <= 20 else status, text="page")

    http = open_http(
        JobSettings(jobs_http_retries=0),
        intervals={"a.com": 0.001},
        transport=httpx.MockTransport(reply),
    )
    budget = DetailBudget(asyncio.get_running_loop().time() + 60)
    token = detail_budget.set(budget)
    pages = await asyncio.gather(*(detail(http.get_text("https://a.com")) for _ in range(300)))
    detail_budget.reset(token)
    assert len([p for p in pages if p]) == 20
    assert asked < 60  # those already on their way, not all 300
    assert budget.refused is not None
    assert not budget.cut  # not again within the hour


async def test_closed_jobs_and_single_failures_do_not_stop_the_others() -> None:
    statuses = [404] * 8 + [405, 200] * 6
    http = open_http(
        JobSettings(),
        intervals={"a.com": 0.0},
        transport=httpx.MockTransport(lambda _r: httpx.Response(statuses.pop(0), text="page")),
    )
    budget = DetailBudget(asyncio.get_running_loop().time() + 60)
    token = detail_budget.set(budget)
    pages = [await detail(http.get_text("https://a.com")) for _ in range(20)]
    detail_budget.reset(token)
    assert len([p for p in pages if p]) == 6
    assert budget.refused is None


async def test_time_over_for_details_keeps_the_job_and_frees_the_host() -> None:
    http = open_http(
        JobSettings(),
        intervals={"a.com": 0.1},
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, text="page")),
    )
    loop = asyncio.get_running_loop()
    budget = DetailBudget(loop.time() + 0.25)
    token = detail_budget.set(budget)
    pages = await asyncio.gather(*(detail(http.get_text("https://a.com")) for _ in range(50)))
    detail_budget.reset(token)
    assert 1 <= len([p for p in pages if p]) <= 4
    assert budget.cut
    started = loop.time()
    await http.get_text("https://a.com")  # those that gave up hold no place in the queue
    assert loop.time() - started < 1
