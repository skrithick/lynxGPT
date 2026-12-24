"""Whole listings, against sites served from memory."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable

import httpx
import pytest
from course_rules import COURSES

from lynxlib.fetch import AsyncFetcher, BlockedError, FetchError, FetchSettings
from lynxlib.listing.find import Found
from lynxlib.listing.page import Page
from lynxlib.listing.reader import ListingReader, NoListing
from lynxlib.listing.source import Reply

SITE = "https://www.acme.com"
Answer = str | httpx.Response | Callable[[httpx.Request], httpx.Response]
Pages = dict[str, Answer]


async def no_wait(_s: float) -> None:
    return None


class Site:
    def __init__(self) -> None:
        self.pages: Pages = {}
        self.asked: list[str] = []
        self.http = AsyncFetcher(
            FetchSettings(fetch_retries=0, fetch_delay_s=0),
            transport=httpx.MockTransport(self.answer),
            sleep=no_wait,
        )

    def answer(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url).removeprefix(SITE)
        self.asked.append(url)
        page = self.pages.get(url)
        if callable(page):
            return page(request)
        if isinstance(page, httpx.Response):
            return page
        return httpx.Response(200 if page else 404, html=page or "")

    async def read(
        self, pages: Pages, path: str = "/courses", kind: type[ListingReader] = ListingReader
    ) -> Found:
        self.pages = pages
        reader = kind(self.http, SITE + path, COURSES)
        return await reader.find(await reader.page(SITE + path))


@pytest.fixture
async def site() -> AsyncIterator[Site]:
    served = Site()
    yield served
    await served.http.aclose()


def card(n: int) -> str:
    return f'<li><a href="/courses/{n}">Pottery number {n}</a><span>Pune, India</span></li>'


def ids(found: Found) -> list[str]:
    return [r["url"][-4:] for r in found.records]


async def test_further_pages_by_their_links(site: Site) -> None:
    pages: Pages = {
        "/courses": f"<ul>{card(1001)}{card(1002)}</ul><a rel='next' href='?page=2'>Next</a>",
        "/courses?page=2": f"<ul>{card(1003)}{card(1002)}</ul>",
    }
    found = await site.read(pages)
    assert ids(found) == ["1001", "1002", "1003"]
    assert found.complete


async def test_a_next_link_without_a_rule_is_followed(site: Site) -> None:
    pages: Pages = {
        "/courses": f"{card(1001)}<a rel='next' href='?after=b'>Next</a>",
        "/courses?after=b": f"{card(1002)}<a rel='next' href='?after=c'>Next</a>",
        "/courses?after=c": card(1003),
    }
    assert ids(await site.read(pages)) == ["1001", "1002", "1003"]


async def test_pages_that_only_a_script_can_turn_leave_it_incomplete(site: Site) -> None:
    body = f"<p>1-2 of 90 courses</p>{card(1001)}{card(1002)}<button>Load more</button>"
    found = await site.read({"/courses": body})
    assert (len(found.records), found.total, found.complete) == (2, 90, False)


async def test_from_a_front_page_to_the_listing(site: Site) -> None:
    pages: Pages = {
        "/": '<a href="/life">Life at Acme</a><a href="/courses">View all courses</a>',
        "/courses": card(1001),
    }
    assert ids(await site.read(pages, "/")) == ["1001"]


async def test_a_sitemap_stands_in_for_a_listing_that_needs_javascript(site: Site) -> None:
    class Choosy(ListingReader):
        def wanted(self, urls: list[str]) -> list[str]:
            return sorted((u for u in urls if "/old/" not in u), reverse=True)

    urls = [f"{SITE}/course/new/{n}" for n in (1001, 1002)] + [f"{SITE}/course/old/1003"]
    pages: Pages = {
        "/courses": "<div id='root'></div>",
        "/robots.txt": f"Sitemap: {SITE}/map.xml\nSitemap: https://elsewhere.com/map.xml",
        "/map.xml": f"<sitemapindex><loc>{SITE}/x.xml</loc><loc>{SITE}/courses.xml</loc>",
        "/courses.xml": "".join(f"<loc>{u}</loc>" for u in urls),
    }
    found = await site.read(pages, kind=Choosy)
    assert found.records == [
        {"url": urls[1], "course_id": urls[1]},
        {"url": urls[0], "course_id": urls[0]},
    ]
    assert found.complete
    assert site.asked[-2:] == ["/courses.xml", "/x.xml"]


async def test_a_json_address_and_its_next_pages(site: Site) -> None:
    def api(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params.get("offset", 0))
        rows = [
            {"courseId": n, "title": f"Pottery number {n}", "url": f"/courses/{n}", "city": "Pune"}
            for n in range(1000 + start, min(1000 + start + 10, 1025))
        ]
        return httpx.Response(200, json={"total": 25, "courses": rows})

    pages: Pages = {f"/api/courses?offset={n}": api for n in range(0, 40, 10)}
    found = await site.read(pages, "/api/courses?offset=0")
    assert len(found.records) == 25
    assert found.complete
    assert found.records[24]["course_id"] == "1024"


async def test_a_reply_that_links_to_its_next_page(site: Site) -> None:
    def rows(first: int) -> list[dict[str, object]]:
        return [
            {"courseId": n, "title": f"Pottery {n}", "url": f"/courses/{n}", "city": "Pune"}
            for n in range(first, first + 3)
        ]

    pages: Pages = {
        "/api/courses": httpx.Response(
            200, json={"total": 6, "courses": rows(1000), "next": f"{SITE}/api/courses?c=b"}
        ),
        "/api/courses?c=b": httpx.Response(200, json={"total": 6, "courses": rows(1003)}),
    }
    found = await site.read(pages, "/api/courses")
    assert len(found.records) == 6
    assert found.complete


async def test_a_page_whose_records_are_kept_elsewhere(site: Site) -> None:
    class Moved(Exception):
        pass

    class Watchful(ListingReader):
        def elsewhere(self, page: Page, replies: list[Reply]) -> Exception | None:
            return Moved(page.links[0][1]) if page.links and not replies else None

    with pytest.raises(Moved, match=r"shared\.example"):
        await site.read({"/courses": '<a href="https://shared.example/acme">x</a>'}, kind=Watchful)


async def test_no_listing_and_refusals(site: Site) -> None:
    with pytest.raises(NoListing):
        await site.read({"/courses": "<div id='root'></div>"})
    with pytest.raises(BlockedError):
        await site.read({"/courses": httpx.Response(403)})
    with pytest.raises(BlockedError):
        await site.read({"/courses": "<title>Just a moment...</title><p>Checking your browser</p>"})
    with pytest.raises(FetchError, match="not a web page"):
        await site.read(
            {"/courses": httpx.Response(200, headers={"content-type": "application/pdf"})}
        )


@pytest.mark.parametrize(
    "host", ["169.254.169.254", "2130706433", "0x7f000001", "[::1]", "localhost", "db.internal"]
)
async def test_links_into_the_machines_own_network_are_not_followed(site: Site, host: str) -> None:
    site.pages = {"/courses": f'<a href="http://{host}/courses">View all courses</a>'}
    reader = ListingReader(site.http, f"{SITE}/courses", COURSES)
    with pytest.raises(NoListing):
        await reader.find(await reader.page(reader.url))
    with pytest.raises(FetchError, match="not a public address"):
        await reader.reply(Reply(f"http://{host}/x", "GET", None, None))
    assert not any(host in asked for asked in site.asked)


async def test_a_private_host_that_is_named_may_be_read(site: Site) -> None:
    site.pages = {"http://127.0.0.1/courses": card(1001)}
    reader = ListingReader(
        site.http, "http://127.0.0.1/courses", COURSES, private_hosts=["127.0.0.1"]
    )
    assert ids(await reader.find(await reader.page(reader.url))) == ["1001"]
