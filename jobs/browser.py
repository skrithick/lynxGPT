"""Tier 2: careers sites that need JavaScript, read through the library's rendered pages.

The browser finds the listing and learns the requests behind it; further pages and job texts are
then read over plain HTTP where the site allows it, which is far faster than clicking.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterable
from collections.abc import Set as AbstractSet
from typing import Any

from jobs.adapters import detect
from jobs.extract import find_platform, read_job
from jobs.generic import Reader, cut_short
from jobs.listing import Listing, Record
from jobs.settings import JobSettings
from lynxlib.fetch import AsyncFetcher, FetchError
from lynxlib.listing.find import Found, best_listing
from lynxlib.listing.links import ids_in
from lynxlib.listing.page import Page
from lynxlib.listing.paging import named_pager
from lynxlib.listing.rendered import PagePool, RenderedPage
from lynxlib.listing.source import PageSource, Reply

FILL_S = 12.0  # how long a page may take to show its jobs
STILL_S = 5.0  # a page that has not changed for this long is done
MAX_ROUNDS = 150  # scrolls and clicks on one listing
QUIET_ROUNDS = 3  # rounds without a new job before a listing counts as read
MAX_RENDERED = 150  # job pages opened in the browser itself, for one listing
# In "load more jobs" and "show all openings".
_NOUNS = "jobs?|positions?|openings?|roles?|results?|opportunities|vacancies"


def _on_platform(url: str) -> bool:
    with contextlib.suppress(ValueError):
        return detect(url) is not None
    return False


class _BrowserReader(Reader):
    """The shared reader, falling back on the open page where plain requests fail."""

    first_try = False

    def __init__(
        self,
        http: AsyncFetcher,
        url: str,
        tab: RenderedPage,
        *,
        private_hosts: Iterable[str],
        details_s: float,
    ) -> None:
        super().__init__(http, url, private_hosts=private_hosts, details_s=details_s)
        self.tab = tab
        self._plain = True  # job pages can be read without the browser
        # The request for one job's text, that job's number in it, and which of its numbers it is.
        self._recipe: tuple[Reply, str, int] | None = None
        self._rendered = 0
        self._turn = asyncio.Lock()  # one page: one job at a time

    async def reply(self, request: Reply) -> Any:
        try:
            return await super().reply(request)
        except FetchError as exc:
            if exc.status == 429:  # asked to slow down, so no second way in
                raise
            return await self.tab.fetch(request)

    async def page(self, url: str) -> PageSource:
        self.check_address(url)
        await self.tab.open(url)
        return (await self.tab.frames())[0]

    async def _look(self) -> Found | None:
        """The listing on the open page, once the page has filled in."""
        loop = asyncio.get_running_loop()
        changed = loop.time()
        deadline = changed + FILL_S
        last: tuple[int, int] | None = None
        options: list[tuple[Page, Found]] = []
        looks = 0
        while True:
            frames = await self.tab.frames()
            now = len(self.tab.replies), sum(len(f.html) for f in frames)
            if now != last:
                last, changed = now, loop.time()
                pages = [Page.of(f) for f in frames]
                asked: list[Reply | str] = [*self.tab.requests, *self.tab.replies]
                if platform := find_platform(pages[0], asked):
                    raise platform
                options = [
                    (p, f) for p in pages if (f := best_listing(p, self.tab.replies, self.rules))
                ]
                looks += bool(options)
            # A second look, as another part of the list may still be on its way.
            settled = looks > 1 or loop.time() - changed > 0.5
            late = loop.time() >= min(deadline, changed + STILL_S)
            if options and (late or (settled and any(f.shown for _, f in options))):
                page, found = max(options, key=lambda o: (o[1].shown, len(o[1].records)))
                await self._more(page, found)
                return found
            if late:
                return None
            await asyncio.sleep(0.7)

    async def hop(self, page: Page, found: Found | None) -> Found | None:
        return await super().hop(Page.of((await self.tab.frames())[0]), found)

    async def listing(self, page: Page, replies: list[Reply]) -> Found | None:
        return await self._look()

    async def _more(self, page: Page, found: Found) -> None:
        """The rest of the listing: by repeated requests if they work, else by hand."""
        before = len(found.records)
        if found.source is not None:
            await self.more_replies(found)
            if found.complete and (len(found.records) > before or found.total == found.rows):
                return
            found.complete = True
        elif await self._plain_pages(page, found):
            return
        await self._by_hand(found)
        found.judge()

    async def _plain_pages(self, page: Page, found: Found) -> bool:
        """Further pages read without the browser. True when that reached the end."""
        plain = Reader(self.http, self.url, private_hosts=self.private_hosts)
        before = len(found.records)
        with contextlib.suppress(FetchError):
            await plain.more_pages(page, found)
        done = found.complete and len(found.records) > before
        found.complete = True
        return done

    async def _by_hand(self, found: Found) -> None:
        """Scrolls and presses "load more" or "next" until no new job shows up."""
        quiet, skip, turned = 0, 0, 1
        old = list(self.tab.replies)
        for _ in range(MAX_ROUNDS):
            if found.total and len(found.records) >= found.total:
                return
            did = await self.tab.more(turned, skip)
            fresh = 0
            replies = [p for p in self.tab.replies if not any(p is o for o in old)]
            old = list(self.tab.replies)
            for source in await self.tab.frames():
                other = best_listing(Page.of(source), replies, self.rules)
                if other is None or (found.shape is not None and other.shape is None):
                    continue  # cards of jobs that were read from JSON, under other ids
                fresh += found.add(other.records)
                if other.source is None or found.source is not None:
                    continue
                if other.total is not None or named_pager(other.source):
                    # The press showed the request that brings more jobs, so repeat that instead.
                    await self.more_replies(other)
                    fresh += found.add(other.records)
                    found.source, found.total = other.source, other.total or found.total
            if fresh:
                quiet, turned = 0, turned + 1
                continue
            quiet += 1
            skip = skip + 1 if did else 0
            if quiet >= QUIET_ROUNDS or (did is None and quiet >= 2):
                return
        found.complete = False

    # one job's page

    async def job(self, record: Record) -> PageSource:
        """A job's page by the cheapest way that shows its text."""
        had = self._recipe
        if (cheap := await self._cheaply(record)) is not None:
            return cheap
        async with self._turn:
            # learned while this one waited
            if self._recipe is not had and (cheap := await self._cheaply(record)) is not None:
                return cheap
            if self._rendered >= MAX_RENDERED:
                cut_short()
                raise FetchError(f"too many job pages need the browser at {self.url}")
            self._rendered += 1
            await self.tab.open(record["url"])
            for wait in (0.5, 1, 2, 4, 0):
                source = (await self.tab.frames())[0]
                if _has_text(source, record):
                    self._plain = False
                    self._learn(record)
                    break
                await asyncio.sleep(wait)
            return source

    async def _cheaply(self, record: Record) -> PageSource | None:
        """A job's text without opening its page, or None."""
        url = record["url"]
        if self._recipe is not None:
            request, old, which = self._recipe
            numbers = _numbers(record)
            if which < len(numbers):
                with contextlib.suppress(FetchError):
                    data = await self.reply(_for_job(request, old, numbers[which]))
                    source = PageSource(url, "", [Reply(url, "GET", None, data)])
                    if _has_text(source, record):
                        return source
        if self._plain:
            try:
                source = await super().page(url)
            except FetchError as exc:
                if exc.status == 429:
                    raise
                return None
            if _has_text(source, record):
                return source
        return None

    def _learn(self, record: Record) -> None:
        """Keeps the request that brought a job's text, to repeat it for the others."""
        for which, number in enumerate(_numbers(record)):
            for reply in self.tab.replies if len(number) >= 3 else ():
                named = number in reply.url or number in (reply.body or "")
                if named and _has_text(PageSource(record["url"], "", [reply]), record):
                    self._recipe = reply, number, which
                    return


def _numbers(record: Record) -> list[str]:
    """What a request for one job may call it: its id, or a number in its address."""
    ats_id = str(record["ats_id"])
    return ["" if "/" in ats_id else ats_id, *ids_in(record["url"])]


def _for_job(request: Reply, old: str, new: str) -> Reply:
    body = request.body.replace(old, new) if request.body else request.body
    return Reply(request.url.replace(old, new), request.method, body, None, request.headers)


def _has_text(source: PageSource, record: Record) -> bool:
    job = read_job(Page.of(source), record.get("title"), source.replies)
    return "description" in job.record


class BrowserPool:
    """The pages of one Chromium, `jobs_browser_parallel` at a time."""

    def __init__(self, settings: JobSettings, *, private_hosts: Iterable[str] = ()) -> None:
        """`private_hosts` are for tests against a local server."""
        self._private_hosts = tuple(private_hosts)
        self._limit_s = settings.jobs_board_timeout_s
        self._details_s = settings.jobs_details_timeout_s
        self._pages = PagePool(
            parallel=settings.jobs_browser_parallel,
            user_agent=settings.jobs_user_agent,
            locale="en-IN",
            private_hosts=self._private_hosts,
        )

    def _page(self, url: str) -> contextlib.AbstractAsyncContextManager[RenderedPage]:
        return self._pages.page(url, may_open=_on_platform, nouns=_NOUNS)

    async def read(self, url: str, http: AsyncFetcher, known: AbstractSet[str]) -> Listing:
        """Every job in India on a careers site, by its rendered pages.

        Raises `FoundPlatform`, `NoListing`, a `FetchError` when the first page can't be read, and
        `TimeoutError` after `jobs_board_timeout_s` with a page of its own.
        """
        # shortcut: the browser slot is held while texts are read over HTTP, release it if slots
        # become the bottleneck
        async with self._page(url) as tab, asyncio.timeout(self._limit_s):
            await tab.open(url)
            reader = _BrowserReader(
                http, url, tab, private_hosts=self._private_hosts, details_s=self._details_s
            )
            return await reader.read((await tab.frames())[0], known)

    async def evidence(self, url: str) -> PageSource:
        """The rendered page and the JSON it asked for."""
        async with self._page(url) as tab:
            await tab.open(url)
            await asyncio.sleep(1)
            await tab.more(0, 1_000)  # only scrolls
            return (await tab.frames())[0]

    async def aclose(self) -> None:
        await self._pages.aclose()
