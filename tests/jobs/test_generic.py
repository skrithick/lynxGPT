"""Tier 1 against sites served from memory."""

from __future__ import annotations

import json
from collections.abc import Callable

import httpx
import pytest

from jobs.adapters._board import DetailBudget, detail_budget
from jobs.extract import FoundPlatform
from jobs.generic import Reader, read_html
from jobs.http import open_http
from jobs.listing import Listing
from jobs.settings import JobSettings
from lynxlib.listing.reader import NoListing

SITE = "https://careers.acme.com"
LONG = "You will design, build and run the services that our customers use every day. " * 10
Pages = dict[str, str | httpx.Response | Callable[[httpx.Request], httpx.Response]]


async def no_wait(_s: float) -> None:
    return None


class Site:
    def __init__(self, pages: Pages) -> None:
        self.pages = pages
        self.asked: list[str] = []

    def answer(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url).removeprefix(SITE)
        self.asked.append(url)
        page = self.pages.get(url)
        if callable(page):
            return page(request)
        if isinstance(page, httpx.Response):
            return page
        return httpx.Response(200 if page else 404, html=page or "")

    async def read(self, path: str = "/jobs", known: frozenset[str] = frozenset()) -> Listing:
        http = open_http(
            JobSettings(jobs_http_retries=0),
            transport=httpx.MockTransport(self.answer),
            sleep=no_wait,
        )
        try:
            return await read_html(SITE + path, http, known)
        finally:
            await http.aclose()


def card(n: int, where: str = "Pune, India") -> str:
    return (
        f'<li><a href="/jobs/{n}">Engineer number {n}</a><span class="location">{where}</span></li>'
    )


def job(n: int, text: str = LONG) -> str:
    return f"<main><h1>Engineer number {n}</h1><h2>About</h2><p>{text}</p></main>"


async def test_pages_details_and_what_is_left_out() -> None:
    pages: Pages = {
        "/jobs": f"<ul>{card(1001)}{card(1002)}</ul><a rel='next' href='/jobs?page=2'>Next</a>",
        "/jobs?page=2": f"<ul>{card(1003, 'Berlin, Germany')}{card(1004)}</ul>",
        **{f"/jobs/{n}": job(n) for n in range(1001, 1005)},
    }
    site = Site(pages)
    known = frozenset({f"{SITE}/jobs/1002"})
    listing = await site.read(known=known)
    assert listing.complete
    assert [r["url"][-4:] for r in listing.records] == ["1001", "1002", "1004"]
    assert "<h2>About</h2>" in listing.records[0]["description"]
    assert "description" not in listing.records[1]  # its stored text is still good
    assert "/jobs/1002" not in site.asked
    assert "/jobs/1003" not in site.asked  # abroad


async def test_a_job_with_no_place_is_kept_only_if_its_page_says_india() -> None:
    body = "".join(card(n, "") for n in (1001, 1002, 1003))
    site = Site(
        {
            "/jobs": f"<ul>{body}</ul>",
            "/jobs/1001": job(1001) + "<p>Location: Chennai</p>",
            "/jobs/1002": job(1002),
            "/jobs/1003": job(1003) + "<p>Location: Berlin, Germany</p>",
        }
    )
    listing = await site.read()
    assert [(r["title"], r["location"]) for r in listing.records] == [
        ("Engineer number 1001", "Chennai")
    ]


async def test_job_pages_left_when_time_is_up(monkeypatch: pytest.MonkeyPatch) -> None:
    budget = DetailBudget(0)
    monkeypatch.setattr("jobs.generic.Reader.first_try", False)
    token = detail_budget.set(budget)
    try:
        site = Site({"/jobs": f"<ul>{card(1001)}</ul>", "/jobs/1001": job(1001)})
        http = open_http(JobSettings(), transport=httpx.MockTransport(site.answer), sleep=no_wait)
        reader = Reader(http, f"{SITE}/jobs", details_s=-1)
        listing = await reader.read(await reader.page(f"{SITE}/jobs"), frozenset())
        await http.aclose()
    finally:
        detail_budget.reset(token)
    assert [("description" in r) for r in listing.records] == [False]
    assert budget.cut


async def test_a_few_refused_pages_among_good_ones_do_not_stop_the_rest() -> None:
    numbers = range(1001, 1041)
    pages: Pages = {f"/jobs/{n}": job(n) for n in numbers}
    refused = [n for n in numbers if n % 4 == 0]
    pages |= {f"/jobs/{n}": httpx.Response(403) for n in refused}
    pages["/jobs"] = f"<ul>{''.join(map(card, numbers))}</ul>"
    listing = await Site(pages).read()
    assert sum("description" in r for r in listing.records) == len(numbers) - len(refused)


async def test_facts_that_only_a_job_page_gives_go_into_its_text() -> None:
    posting = {"@type": "JobPosting", "title": "Engineer number 1001", "description": LONG,
               "employmentType": "FULL_TIME", "datePosted": "2026-12-01"}  # fmt: skip
    data = f'<script type="application/ld+json">{json.dumps(posting)}</script>'
    site = Site({"/jobs": f"<ul>{card(1001)}</ul>", "/jobs/1001": data})
    [record] = (await site.read()).records
    assert "Job type: full time" in record["description"]
    assert "job_type" not in record
    assert record["posted_date"] == "2026-12-01"


async def test_a_sitemap_stands_in_for_a_listing_that_needs_javascript() -> None:
    urls = [f"{SITE}/job/pune/{n}" for n in (1001, 1002)] + [f"{SITE}/job/london/1003"]
    site = Site(
        {
            "/jobs": "<div id='root'></div>",
            "/robots.txt": f"Sitemap: {SITE}/map.xml",
            "/map.xml": "<urlset>" + "".join(f"<loc>{u}</loc>" for u in urls) + "</urlset>",
            "/job/pune/1001": job(1001) + "<p>Location: Pune</p>",
        }
    )
    listing = await site.read()
    assert [r["title"] for r in listing.records] == ["Engineer number 1001"]  # 1002 answers 404
    assert "/job/london/1003" not in site.asked


@pytest.mark.parametrize(
    "body",
    [
        "<div id='root'></div>",
        '<a href="/life">Life at Acme</a>',
        # a pager that only a script can turn
        f"<p>1-2 of 90 jobs</p><ul>{card(1001)}{card(1002)}</ul><button>Load more</button>",
    ],
)
async def test_the_next_tier_gets_what_this_one_cannot_read_whole(body: str) -> None:
    with pytest.raises(NoListing):
        await Site({"/jobs": body}).read()


async def test_job_pages_without_text_go_to_the_next_tier() -> None:
    shell = "<div id='root'>Loading</div>"
    pages: Pages = {f"/jobs/{n}": shell for n in (1001, 1002)}
    with pytest.raises(NoListing, match="no text"):
        await Site({"/jobs": f"<ul>{card(1001)}{card(1002)}</ul>", **pages}).read()


async def test_a_platform_on_the_job_pages_is_found() -> None:
    apply = '<a href="https://boards.greenhouse.io/acme/jobs/1">Apply now</a>'
    site = Site({"/jobs": f"<ul>{card(1001)}</ul>", "/jobs/1001": job(1001) + apply})
    with pytest.raises(FoundPlatform) as caught:
        await site.read()
    assert caught.value.platform == "greenhouse"
