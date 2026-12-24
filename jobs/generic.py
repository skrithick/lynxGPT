"""Tier 1 for a careers site on no known platform: plain requests, no browser and no LLM."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterable
from collections.abc import Set as AbstractSet

from jobs.adapters._board import GONE, detail_budget, with_facts
from jobs.extract import (
    JOB_RULES,
    FoundPlatform,
    find_platform,
    in_india,
    may_be_in_india,
    names_place,
    outside_india,
    read_job,
    settle_years,
)
from jobs.listing import Listing, Record
from lynxlib.core.log import get_logger
from lynxlib.fetch import AsyncFetcher, BlockedError, FetchError, HttpError, host_of
from lynxlib.listing.find import Found
from lynxlib.listing.page import Page
from lynxlib.listing.reader import ListingReader, NoListing
from lynxlib.listing.source import PageSource, Reply

log = get_logger("jobs.generic")

SAMPLE = 3  # job pages read first, to learn how this site serves them
MAX_BLOCKS = 3  # refused job pages before the rest are left alone
ENOUGH_JOBS = 100  # with no total given, a listing this long is kept though it may lack some
DETAILS_S = 1200.0  # for the job pages of one site; the next run reads the rest
FACTS = {"job_type": "Job type", "salary_text": "Salary", "experience_level": "Experience"}


def cut_short() -> None:
    """Tells the pipeline that jobs were left without their text, so it comes back soon."""
    if (budget := detail_budget.get()) is not None:
        budget.cut = True


class Reader(ListingReader):
    """Reads one site's listing and its jobs' own pages.

    The browser tier overrides `page`, `reply` and `job` to use a real page when plain requests
    fail.
    """

    first_try = True  # a site that this tier reads only in part is left to the next one

    def __init__(
        self,
        http: AsyncFetcher,
        url: str,
        *,
        private_hosts: Iterable[str] = (),  # for tests against a local server
        details_s: float = DETAILS_S,
    ) -> None:
        super().__init__(http, url, JOB_RULES, private_hosts=private_hosts)
        self.details_s = details_s

    def elsewhere(self, page: Page, replies: list[Reply]) -> FoundPlatform | None:
        return find_platform(page, replies)

    def wanted(self, urls: list[str]) -> list[str]:
        """Titles come from the jobs' own pages, so India's go first when the address says so."""
        kept = [u for u in urls if may_be_in_india(u)]
        return sorted(kept, key=lambda u: not in_india(re.sub(r"[-/_]", " ", u)))

    async def read(self, source: PageSource, known: AbstractSet[str]) -> Listing:
        """Every job in India on the site, from its first page. `known` ids need no text."""
        return await self.finish(await self.find(source), known)

    async def finish(self, found: Found, known: AbstractSet[str]) -> Listing:
        """The jobs in India with their text, read from each job's page where the list has none."""
        for record in found.records:
            settle_years(record)
        if self.first_try and not found.complete:
            enough = 0.8 * found.total if found.total else ENOUGH_JOBS
            if len(found.records) < enough:
                raise NoListing(
                    f"{len(found.records)} jobs of {found.total or 'more'} read by requests"
                )
        address = re.sub(r"[-/_=&?.+]|%20", " ", self.url)
        placed = in_india(address) or host_of(self.url).endswith(".in")
        near = [r for r in found.records if not outside_india(r.get("location"))]
        # Without a place in the list, only the job's page says whether it is in India.
        kept: dict[int, bool] = {}
        todo = []
        for record in near:
            where = record.get("location")
            has_text = "description" in record and (in_india(where) or bool(placed and where))
            if has_text or (record["ats_id"] in known and in_india(where)):
                kept[id(record)] = _settle(record, None, placed)
            else:
                todo.append(record)
        kept |= await self._details(todo, placed)
        records = [r for r in near if kept.get(id(r))]
        lost = sum(id(r) not in kept for r in near)
        log.info(
            "jobs.listing_read",
            "Listing read",
            url=self.url,
            listed=len(found.records),
            kept=len(records),
            unread=lost,
        )
        return Listing(records, found.complete and not lost)

    async def _details(self, todo: list[Record], placed: bool) -> dict[int, bool]:
        """Fills in each record from its page, and says which are jobs in India.

        A record is left out of the answer when its page could not be read and nothing else
        places it, so nobody knows.
        """
        loop = asyncio.get_running_loop()
        until = loop.time() + self.details_s
        kept: dict[int, bool] = {}
        gone: set[int] = set()
        blocks = 0
        boards: list[FoundPlatform | None] = []

        async def one(record: Record, sampling: bool = False) -> None:
            nonlocal blocks
            detail = None
            if loop.time() > until:
                cut_short()
            elif blocks < MAX_BLOCKS:
                try:
                    source = await self.job(record)
                    page = Page.of(source)
                    if sampling:
                        boards.append(find_platform(page, source.replies))
                    detail = read_job(page, record.get("title"), source.replies)
                except BlockedError:
                    blocks += 1
                except HttpError as exc:
                    if exc.status in GONE:  # listed, but already closed
                        gone.add(id(record))
                    else:  # sites refuse with other codes than a 403, too
                        blocks += 1
                except FetchError as exc:
                    log.info("jobs.page_failed", "Job page not read", error=str(exc))
            if id(record) in gone or (detail is not None and detail.gone):
                gone.add(id(record))
                kept[id(record)] = False
                return
            if detail is not None:
                extra = detail.record
                # As text: a known job's page is not read again, so a key from it would be lost.
                facts = {FACTS[k]: extra[k] for k in FACTS if k in extra and k not in record}
                if text := with_facts(extra.get("description"), facts):
                    record.setdefault("description", text)
                for key in ("title", "posted_date"):
                    if key in extra:
                        record.setdefault(key, extra[key])
                if "location" in extra and not names_place(record.get("location")):
                    record["location"] = extra["location"]
            if "title" not in record:
                return
            if detail is None and not in_india(record.get("location")) and not placed:
                return
            kept[id(record)] = _settle(record, detail.in_india if detail else None, placed)

        step = max(1, len(todo) // SAMPLE)
        sample = todo[::step][:SAMPLE]
        await asyncio.gather(*(one(r, sampling=True) for r in sample))
        first = boards[0] if boards else None
        if first and all(b and b.config == first.config for b in boards):
            raise first
        texts = ["description" in r for r in sample if id(r) not in gone]
        if self.first_try and texts and not any(texts):
            raise NoListing(f"the job pages of {self.url} show no text without a browser")
        sampled = {id(r) for r in sample}
        rest = [r for r in todo if id(r) not in sampled]
        await asyncio.gather(*(one(r) for r in rest))
        return kept

    async def job(self, record: Record) -> PageSource:
        """One job's own page."""
        return await self.page(record["url"])


def _settle(record: Record, page_in_india: bool | None, placed: bool) -> bool:
    """Whether a job is in India, with a place that can be read as such. Unknown means no.

    `placed` is the site's own address saying India; `page_in_india` is the job's page naming it.
    """
    where = record.get("location")
    if outside_india(where):
        return False
    if in_india(where):
        return True
    if not placed and not page_in_india:
        return False
    # "Bhiwandi" is a place the parser doesn't know; "3 Locations" is none at all.
    if where and not re.search(r"\d", where):
        record["location"] = f"{where}, India"
    else:
        record["location"] = "India"
    return True


async def read_html(url: str, http: AsyncFetcher, known: AbstractSet[str]) -> Listing:
    """Every job in India on a careers site, by plain requests.

    Raises `FoundPlatform` when a known platform serves the site, `NoListing` when the page has no
    listing that can be read whole this way, and the `FetchError`s of the first page.
    """
    reader = Reader(http, url)
    return await reader.read(await reader.page(url), known)
