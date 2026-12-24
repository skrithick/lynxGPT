"""Reads the whole listing of one site by plain requests: no browser and no model."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Iterable
from functools import partial
from typing import Any
from urllib.parse import urlsplit

from lynxlib.core.errors import LynxError
from lynxlib.core.log import get_logger
from lynxlib.documents.dom import is_bot_check
from lynxlib.fetch import (
    AsyncFetcher,
    BlockedError,
    FetchError,
    HttpError,
    canonical_url,
    host_of,
    read_json,
    registrable_domain,
    sitemap_urls,
)
from lynxlib.fetch.addresses import permitted
from lynxlib.listing.find import Found, best_listing, has_more
from lynxlib.listing.links import is_record_address, listing_links
from lynxlib.listing.page import Page
from lynxlib.listing.paging import (
    Pager,
    bigger,
    named_pager,
    next_link,
    page_rule,
    pagers,
    reply_next,
    with_param,
)
from lynxlib.listing.rules import ListingRules, Record
from lynxlib.listing.source import PageSource, Reply

log = get_logger("listing")

MAX_PAGES = 300  # of one listing
MAX_AT_ONCE = 8  # pages of one listing asked for together
MAX_HOPS = 3  # links tried from a site's page to its listing
SMALL_LISTING = 20  # a shorter one may be the "featured" part of a larger one
MAX_SITEMAPS = 6
MAX_SITEMAP_RECORDS = 500
MAX_PAGE_BYTES = 20_000_000


class NoListing(LynxError):
    """The page was read, but it shows no listing."""

    code = "no_listing"


class ListingReader:
    """Finds one site's listing and reads its further pages.

        found = await reader.find(await reader.page(url))

    A subclass can fetch in another way (`page`, `reply`), stop at a page that says the records are
    kept elsewhere (`elsewhere`), and choose among the addresses of a sitemap (`wanted`).
    `private_hosts` are exact names that links may lead to though they are not public.
    """

    def __init__(
        self,
        http: AsyncFetcher,
        url: str,
        rules: ListingRules,
        *,
        private_hosts: Iterable[str] = (),
    ) -> None:
        self.http = http
        self.url = url
        self.rules = rules
        self.private_hosts = tuple(private_hosts)

    # what a subclass may replace

    async def page(self, url: str) -> PageSource:
        """A page, or the JSON at an address that gives no page. Raises `FetchError`."""
        self.check_address(url)
        resp = await self.http.request("GET", url)
        kind = resp.headers.get("content-type", "").lower()
        if len(resp.content) > MAX_PAGE_BYTES or re.search(r"pdf|image/|video/|octet-stream", kind):
            raise FetchError(f"not a web page: {url}", resp.status)
        if "json" in kind:
            return PageSource(resp.url, "", [Reply(resp.url, "GET", None, read_json(resp))])
        html = resp.text
        if is_bot_check(html):
            raise BlockedError(f"bot check at {resp.url}", resp.status)
        return PageSource(resp.url, html)

    async def reply(self, request: Reply) -> Any:
        """The JSON for a request the page made, or one made from it. Same method and body."""
        self.check_address(request.url)
        headers = {"Accept": "application/json, text/plain, */*", "Referer": self.url}
        headers |= request.headers
        return read_json(
            await self.http.request(
                request.method, request.url, headers=headers, content=request.body
            )
        )

    def elsewhere(self, page: Page, replies: list[Reply]) -> Exception | None:
        """What to raise instead of reading this page's listing."""
        return None

    def wanted(self, urls: list[str]) -> list[str]:
        """Which of a sitemap's record addresses to keep, those to read first in front."""
        return urls

    # the listing

    def check_address(self, url: str) -> None:
        """Links come from the page, so they may not lead into this machine's own network."""
        # an early no; `AsyncFetcher` checks again where it connects
        host = host_of(url)
        # "2130706433" and "0x7f000001" are 127.0.0.1 to a resolver
        number = re.fullmatch(r"[\d.]+|0x.*|.*:.*", host) is not None
        if (number or host == "localhost" or host.endswith(".internal")) and not permitted(
            host, host, self.private_hosts
        ):
            raise FetchError(f"not a public address: {url}")

    async def find(self, source: PageSource) -> Found:
        """The site's listing: on this page, behind a link from it, or in its sitemap.

        Its `complete` is False when some records may be missing. Raises `NoListing`, or what
        `elsewhere` gave.
        """
        page = Page.of(source)
        found = await self.listing(page, source.replies)
        if found is None or len(found.records) < SMALL_LISTING:
            found = await self.hop(page, found)
        if found is None or not found.complete:
            found = await self._sitemap(page.url, found)
        if found is None:
            raise NoListing(f"no listing at {page.url}")
        return found

    async def hop(self, page: Page, found: Found | None) -> Found | None:
        """The listing behind one of the page's links, if it is longer than `found`."""
        for url in listing_links(page, self.rules)[:MAX_HOPS]:
            try:
                source = await self.page(url)
            except FetchError as exc:
                log.info("listing.hop_failed", "Link not read", url=url, error=str(exc))
                continue
            other = await self.listing(Page.of(source), source.replies)
            if other and (found is None or len(other.records) > len(found.records)):
                found = other
                if len(found.records) >= SMALL_LISTING:
                    break
        return found

    async def listing(self, page: Page, replies: list[Reply]) -> Found | None:
        """The page's listing with all its further pages."""
        if other := self.elsewhere(page, replies):
            raise other
        found = best_listing(page, replies, self.rules)
        if found is None:
            return None
        if found.source is not None:
            await self.more_replies(found)
        else:
            await self.more_pages(page, found)
        return found

    async def _sweep(self, found: Found, get: Callable[[int], Awaitable[list[Record]]]) -> bool:
        """Adds pages 2, 3 and on until they bring nothing new. False if page 2 already did."""
        at, width = 1, 1
        while at <= MAX_PAGES:
            pages = range(at, min(at + width, MAX_PAGES + 1))
            results = await asyncio.gather(*(get(n) for n in pages), return_exceptions=True)
            fresh = 0
            for result in results:
                if isinstance(result, list):
                    fresh += found.add(result)
                elif isinstance(result, HttpError):  # past the end
                    continue
                elif isinstance(result, FetchError):
                    if at > 1:
                        found.complete = False
                else:
                    raise result
            if not fresh:
                return at > 1
            at += len(pages)
            if found.total and len(found.records) >= found.total:
                return True
            width = min(width * 2, MAX_AT_ONCE)
        found.complete = False
        return True

    async def more_replies(self, found: Found) -> None:
        """Repeats the request behind a listing for its next pages, each proved by new records."""
        source, shape = found.source, found.shape
        if source is None or shape is None:
            return
        base = found.records[0]["url"]

        if found.total == found.rows:
            return
        if (big := bigger(source, found.rows)) is not None:
            try:
                data = await self.reply(big)
            except FetchError:
                data = None
            rows = len(shape.items(data))
            if rows > found.rows and (records := shape.records(data, base)):
                found.add(records)
                found.rows, source = rows, big
        if found.total is None and not _full_page(found.rows) and not named_pager(source):
            return
        first = source

        async def turn(pager: Pager, n: int) -> list[Record]:
            return shape.records(await self.reply(pager.turn(first, n)), base)

        for pager in pagers(first, found.rows):
            if await self._sweep(found, partial(turn, pager)):
                break
        else:
            await self._follow_replies(found, source, base)
        found.judge()

    async def _follow_replies(self, found: Found, source: Reply, base: str) -> None:
        """For a reply that carries the address of its next page."""
        shape, data = found.shape, source.data
        for _ in range(MAX_PAGES):
            url = reply_next(data, source.url)
            if url is None or shape is None or host_of(url) != host_of(source.url):
                return
            try:
                data = await self.reply(Reply(url, "GET", None, None, source.headers))
            except FetchError:
                found.complete = False
                return
            if not found.add(shape.records(data, base)):
                return

    async def more_pages(self, page: Page, found: Found) -> None:
        """Further pages of an HTML listing: by its links, else by the usual parameter."""

        async def read(url: str) -> list[Record]:
            source = await self.page(url)
            other = best_listing(Page.of(source), source.replies, self.rules)
            return other.records if other else []

        if found.total and len(found.records) >= found.total:
            return
        url = next_link(page)
        more = has_more(page, self.rules) or bool(found.total and found.total > len(found.records))
        if url is None and not more and len(found.records) < SMALL_LISTING:
            return
        rule = page_rule(page.url, url or with_param(page.url, "page", 2))
        if rule is not None:
            turned = await self._sweep(found, lambda n: read(rule(n)))
            if not turned and more:
                found.complete = False
        elif url is not None:
            await self._follow_pages(url, found)
        found.judge()

    async def _follow_pages(self, url: str | None, found: Found) -> None:
        for _ in range(MAX_PAGES):
            if url is None:
                return
            try:
                source = await self.page(url)
            except FetchError:
                found.complete = False
                return
            page = Page.of(source)
            other = best_listing(page, source.replies, self.rules)
            if other is None or not found.add(other.records):
                return
            url = next_link(page)
        found.complete = False

    async def _sitemap(self, url: str, found: Found | None) -> Found | None:
        """Records from the site's sitemap, when its listing can't be read whole."""
        if found is not None and found.shape is not None:
            return found  # its ids are not addresses, so the two lists can't be joined
        listed = await self._sitemap_addresses(url)
        shown = {canonical_url(r["url"]) for r in found.records} if found else set()
        if len(listed) <= len(shown) or (shown and len(shown & listed.keys()) < 0.5 * len(shown)):
            return found
        missing = [key for key in listed if key not in shown]
        # Their titles are on the records' own pages.
        records: list[Record] = [
            {"url": listed[key], self.rules.id_field: key} for key in missing[:MAX_SITEMAP_RECORDS]
        ]
        if found is None:
            found = Found(records, self.rules.id_field)
        else:
            found.add(records)
        found.complete = len(missing) <= MAX_SITEMAP_RECORDS
        return found

    async def _sitemap_addresses(self, url: str) -> dict[str, str]:
        """The wanted record addresses in the site's sitemaps, by their canonical form."""
        rules = self.rules
        parts = urlsplit(url)
        root = f"{parts.scheme}://{parts.netloc}"
        todo, seen = [f"{root}/sitemap.xml"], 0
        listed: dict[str, str] = {}
        try:
            robots = await self.http.get_text(f"{root}/robots.txt")
            todo = re.findall(r"(?im)^\s*sitemap:\s*(\S+)", robots)[:3] or todo
        except FetchError:
            pass
        while todo and seen < MAX_SITEMAPS:
            seen += 1
            address = todo.pop(0)
            if registrable_domain(address) != registrable_domain(url):
                continue
            try:
                self.check_address(address)
                resp = await self.http.request("GET", address)
            except FetchError:
                continue
            urls, nested = sitemap_urls(resp.content, max_bytes=MAX_PAGE_BYTES)
            if nested:
                urls.sort(
                    key=lambda u: not (rules.record_key.search(u) or rules.section_word.search(u))
                )
                todo = urls[:MAX_SITEMAPS] + todo
            else:
                listed |= {canonical_url(u): u for u in urls if is_record_address(u, rules)}
        return {canonical_url(u): u for u in self.wanted(list(listed.values()))}


def _full_page(rows: int) -> bool:
    """A round number of records: one page of several, more likely than the whole list."""
    return rows >= 6 and (rows % 5 == 0 or rows % 4 == 0)
