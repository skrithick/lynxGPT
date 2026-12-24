"""Fetching the institute's notices and pages, and storing what is new or changed.

A document's change hash covers what its text is made of, as read locally for free: an unchanged
one is neither converted nor embedded, and rows of the earlier backend count as unchanged.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime

from pydantic import BaseModel
from sqlalchemy import Update, select, update

from lynxlib.core.errors import ConfigError, LLMAuthError, LLMDisabledError, LLMQuotaError
from lynxlib.core.log import get_logger
from lynxlib.crawl import SitemapEntry, read_sitemap
from lynxlib.documents import (
    Converter,
    Document,
    DocumentError,
    Reading,
    content_hash,
    find_date,
    first_line,
    read_html,
    read_pdf,
    title_from_url,
)
from lynxlib.fetch import (
    DisallowedError,
    Fetcher,
    FetchError,
    HttpError,
    Response,
    prefetch,
)
from lynxlib.storage import StorageError
from nitt.app import Nitt
from nitt.models import Notice, NoticeVersion, SitePage
from nitt.parse import attachment_links, notice_heading, notice_links
from nitt.rules import CONTENT, NOTICES_URL, PREVIOUS_NOTICES_URL, is_dead_page

log = get_logger("nitt.ingest")

WORKERS = 6
PROGRESS_EVERY = 10
INCOMPLETE = "incomplete:"  # before the hash of a document that still needs converting
_HTML_TYPES = ("text/html", "application/xhtml+xml", "")
_LIST_URLS = frozenset({NOTICES_URL, PREVIOUS_NOTICES_URL})
# No later item would fare better.
_STOPS = (LLMDisabledError, LLMAuthError, LLMQuotaError, ConfigError, StorageError)


class IngestSummary(BaseModel):
    new: int
    changed: int
    unchanged: int
    failed: int


class SiteIngestSummary(BaseModel):
    scraped: int
    unchanged: int
    skipped: int
    failed: int


@dataclass(frozen=True)
class _Download:
    docs: tuple[Document, ...]  # the page or PDF itself, then a notice's attachments
    raw: str | bytes
    ext: str

    @property
    def hash(self) -> str:
        return content_hash(*(doc.fingerprint for doc in self.docs))


def _get(fetcher: Fetcher, url: str) -> Response:
    response = fetcher.get(url)
    if response.status != 200:
        raise FetchError(f"HTTP {response.status} for {url}", response.status)
    return response


def _download(nitt: Nitt, fetcher: Fetcher, url: str, *, attachments: bool) -> _Download:
    """Fetch and read one document. Runs in a worker thread."""
    settings = nitt.deps.settings
    response = _get(fetcher, url)
    if response.content.startswith(b"%PDF") or response.content_type == "application/pdf":
        doc = read_pdf(response.content, url, min_chars_per_page=settings.pdf_min_chars_per_page)
        return _Download((doc,), response.content, "pdf")
    if response.content_type not in _HTML_TYPES:
        raise DocumentError(f"Neither HTML nor PDF ({response.content_type}) at {url}")
    html = response.text
    if is_dead_page(html):
        raise DocumentError(f"The site says there is no page at {url}")
    doc = read_html(html, url, selector=CONTENT, min_chars=settings.html_min_chars)
    attached = _attachments(nitt, fetcher, html) if attachments else []
    return _Download((doc, *attached), html, "html")


def _attachments(nitt: Nitt, fetcher: Fetcher, html: str) -> list[Document]:
    """The linked PDFs in the page's order, repeats included. One that is gone, damaged or off the
    institute's domain is left out; any other error is raised, so that the notice is retried."""
    links = attachment_links(html)
    read: dict[str, Document] = {}
    for url in dict.fromkeys(links):
        try:
            content = _get(fetcher, url).content
            min_chars = nitt.deps.settings.pdf_min_chars_per_page
            read[url] = read_pdf(content, url, min_chars_per_page=min_chars)
        except (DisallowedError, DocumentError, HttpError) as exc:
            if isinstance(exc, HttpError) and exc.status not in (404, 410):
                raise
            log.warning(
                "ingest.attachment_left_out",
                "Left out an attachment",
                url=url,
                reason=exc.message,
            )
    return [read[url] for url in links if url in read]


def _converted_key(doc: Document) -> str:
    # A scan goes by its file. A page to render goes by its address too: pages built by
    # JavaScript can have the same local text.
    parts = (doc.fingerprint,) if doc.convert == "ocr" else (doc.url, "\n", doc.fingerprint)
    return f"converted/{content_hash(*parts)}.md"


class _Run:
    def __init__(
        self, nitt: Nitt, fetcher: Fetcher, converter: Converter, *, redo_scans: bool
    ) -> None:
        self.nitt = nitt
        self.fetcher = fetcher
        self.converter = converter
        self.redo_scans = redo_scans
        self.counts: Counter[str] = Counter()
        self.unchanged_ids: list[int] = []

    def now(self) -> datetime:
        return self.nitt.deps.clock.now().replace(tzinfo=None)  # stored times are naive UTC

    async def _converted(self, doc: Document) -> Reading:
        """Stored once converted, so that no later failure pays for it again."""
        if doc.convert is None:
            return Reading(doc.text, complete=True)
        key = _converted_key(doc)
        saved = await self.nitt.store.get(key)
        if saved is not None:
            return Reading(saved.decode("utf-8", errors="replace"), complete=True)
        reading = await self.converter.read(doc)
        if reading.complete:
            await self.nitt.store.put(key, reading.text, "text/markdown; charset=utf-8")
        return reading

    async def _lacks_a_scan(self, docs: tuple[Document, ...]) -> bool:
        for doc in docs:
            if doc.convert == "ocr" and await self.nitt.store.get(_converted_key(doc)) is None:
                return True
        return False

    async def text_of(self, download: _Download, stored: str | None) -> tuple[str, str] | None:
        """The hash to store and the text, or None if the row is to stay as it is."""
        hash_ = download.hash
        if stored == hash_ and not (self.redo_scans and await self._lacks_a_scan(download.docs)):
            return None
        readings: dict[Document, Reading] = {}
        for doc in download.docs:
            if doc not in readings:
                readings[doc] = await self._converted(doc)
        complete = all(reading.complete for reading in readings.values())
        if not complete and stored in (hash_, INCOMPLETE + hash_):
            return None  # what is stored is at least as good
        text = "\n".join(readings[doc].text for doc in download.docs)
        return (hash_ if complete else INCOMPLETE + hash_), text

    async def write(self, statement: Update) -> None:
        async with self.nitt.deps.db.session() as s, s.begin():
            await s.execute(statement)

    async def each[T](
        self,
        items: list[T],
        load: Callable[[T], _Download],
        save: Callable[[T, _Download], Awaitable[str]],
        *,
        enough: Callable[[], bool] = lambda: False,
    ) -> None:
        """`save` every item in order, counting what it says became of each."""
        seen = 0
        # Closing drops the downloads that have not started.
        async with aclosing(prefetch(items, load, workers=WORKERS)) as loaded:
            async for item, future in loaded:
                if enough():
                    break
                seen += 1
                if seen % PROGRESS_EVERY == 0:
                    log.info("ingest.progress", "Ingesting", done=seen, total=len(items))
                try:
                    self.counts[await save(item, future.result())] += 1
                except _STOPS:
                    raise
                except DisallowedError as exc:
                    self.counts["skipped"] += 1
                    log.warning("ingest.left_out", "Left out a link", reason=exc.message)
                except Exception as exc:
                    self.counts["failed"] += 1
                    log.warning(
                        "ingest.failed",
                        "Could not ingest; the next run tries again",
                        item=item,
                        error=type(exc).__name__,
                        reason=str(exc),
                    )


@asynccontextmanager
async def _running(
    nitt: Nitt,
    model: type[Notice] | type[SitePage],
    stamp: str,
    *,
    redo_scans: bool,
) -> AsyncIterator[_Run]:
    """A run's fetcher and converter. The unchanged rows' `stamp` column is written in one batch
    at the end, also of a run that is stopped."""
    nitt.deps.llm.ensure_ready()  # a missing setting costs nothing
    await nitt.store.ensure_bucket()
    with nitt.fetcher() as fetcher:
        async with nitt.converter() as converter:
            run = _Run(nitt, fetcher, converter, redo_scans=redo_scans)

            async def touch() -> None:
                if run.unchanged_ids:
                    rows = update(model).where(model.id.in_(run.unchanged_ids))
                    await run.write(rows.values({stamp: run.now()}))

            try:
                yield run
            except BaseException:
                try:
                    await touch()
                except Exception as exc:  # the error that stopped the run is the one to raise
                    log.warning(
                        "ingest.touch_failed",
                        "Could not record the unchanged items",
                        error=type(exc).__name__,
                    )
                raise
            await touch()
            log.info("ingest.done", "Ingested", table=model.__tablename__, **run.counts)


async def ingest_notices(nitt: Nitt, *, redo_scans: bool = False) -> IngestSummary:
    """Fetch the notice list and every notice on it. `redo_scans` also converts, for credits, the
    unchanged scans that have no stored conversion."""
    async with _running(nitt, Notice, "last_checked_at", redo_scans=redo_scans) as run:
        listing = (await asyncio.to_thread(_get, run.fetcher, NOTICES_URL)).text
        links = [] if is_dead_page(listing) else notice_links(listing)
        if not links:
            log.warning("ingest.no_notices", "The list of notices holds no links")
        async with nitt.deps.db.read() as s:
            columns = (Notice.canonical_url, Notice.id, Notice.current_hash, Notice.version_count)
            known = {
                url: (id_, hash_, n) for url, id_, hash_, n in await s.execute(select(*columns))
            }

        async def save(url: str, download: _Download) -> str:
            notice_id, stored, versions = known.get(url, (None, None, 0))
            read = await run.text_of(download, stored)
            if read is None:
                assert notice_id is not None
                run.unchanged_ids.append(notice_id)
                return "unchanged"
            hash_, text = read
            completes = stored == INCOMPLETE + download.hash  # the same document, now converted
            title = download.docs[0].title or first_line(text) or title_from_url(url)
            issued = find_date(text)
            key = f"notices/{download.hash}.{download.ext}"
            if stored == download.hash:
                # A scan being redone: marked first, so that any later run finishes it should
                # this one stop before the new text is stored.
                marked = update(Notice).where(Notice.id == notice_id)
                await run.write(marked.values(current_hash=INCOMPLETE + download.hash))
            await nitt.store.put(key, download.raw)
            chunks = await nitt.corpus.embed(
                notice_heading(title, issued),
                text,
                reuse=None if notice_id is None else ("notices", notice_id),
            )
            now = run.now()
            number = versions if completes else versions + 1
            async with nitt.deps.db.session() as s, s.begin():
                if notice_id is None:
                    notice = Notice(canonical_url=url, first_seen_at=now)
                    s.add(notice)
                else:
                    notice = await s.get_one(Notice, notice_id)
                notice.title, notice.published_at = title, issued
                notice.current_hash, notice.version_count = hash_, number
                notice.last_checked_at = now
                await s.flush()
                if completes:
                    await s.execute(
                        update(NoticeVersion)
                        .where(
                            NoticeVersion.notice_id == notice.id,
                            NoticeVersion.version_no == number,
                        )
                        .values(content_hash=hash_, raw_snapshot_key=key, text=text)
                    )
                else:
                    s.add(
                        NoticeVersion(
                            notice_id=notice.id,
                            version_no=number,
                            content_hash=hash_,
                            raw_snapshot_key=key,
                            text=text,
                            created_at=now,
                        )
                    )
                await nitt.corpus.replace(s, "notices", notice.id, chunks)
            known[url] = (notice.id, hash_, number)
            return "changed" if versions else "new"

        def load(url: str) -> _Download:
            return _download(nitt, run.fetcher, url, attachments=True)

        await run.each(links, load, save)
    return IngestSummary(
        new=run.counts["new"],
        changed=run.counts["changed"],
        unchanged=run.counts["unchanged"],
        failed=run.counts["failed"],
    )


def _wanted(entry: SitemapEntry, threshold: str) -> bool:
    """Not a notice list or a notice (`ingest_notices` reads those), and relevant enough."""
    if entry["relevance"] == "skip" or (threshold == "high" and entry["relevance"] != "high"):
        return False
    return entry["url"] not in _LIST_URLS and entry["discovered_from"] not in _LIST_URLS


async def ingest_site(
    nitt: Nitt, *, max_new: int | None = None, redo_scans: bool = False
) -> SiteIngestSummary:
    """Fetch the pages of the crawl's sitemap. With `max_new`, only pages that are not in the
    database yet, and no more than that many of them are stored."""
    async with _running(nitt, SitePage, "last_scraped_at", redo_scans=redo_scans) as run:
        entries = read_sitemap(nitt.settings.nitt_sitemap_path)
        async with nitt.deps.db.read() as s:
            columns = (SitePage.url, SitePage.id, SitePage.content_hash)
            known = {url: (id_, hash_) for url, id_, hash_ in await s.execute(select(*columns))}
        if max_new is not None:
            entries = [e for e in entries if e["url"] not in known]
        threshold = nitt.deps.settings.crawl_threshold
        urls = [e["url"] for e in entries if _wanted(e, threshold)]
        run.counts["skipped"] = len(entries) - len(urls)

        async def save(url: str, download: _Download) -> str:
            page_id, stored = known.get(url, (None, None))
            read = await run.text_of(download, stored)
            if read is None:
                assert page_id is not None
                run.unchanged_ids.append(page_id)
                return "unchanged"
            hash_, text = read
            title = download.docs[0].title or url
            key = f"pages/{hashlib.sha256(url.encode()).hexdigest()[:16]}.{download.ext}"
            if stored == download.hash:  # a scan being redone; as for a notice
                marked = update(SitePage).where(SitePage.id == page_id)
                await run.write(marked.values(content_hash=INCOMPLETE + download.hash))
            await nitt.store.put(key, download.raw)
            chunks = await nitt.corpus.embed(
                title, text, reuse=None if page_id is None else ("site_pages", page_id)
            )
            async with nitt.deps.db.session() as s, s.begin():
                if page_id is None:
                    page = SitePage(url=url, content_type=download.ext)
                    s.add(page)
                else:
                    page = await s.get_one(SitePage, page_id)
                page.title, page.snapshot_key, page.content_hash = title, key, hash_
                page.last_scraped_at = run.now()
                await s.flush()
                await nitt.corpus.replace(s, "site_pages", page.id, chunks)
            known[url] = (page.id, hash_)
            return "scraped"

        def load(url: str) -> _Download:
            return _download(nitt, run.fetcher, url, attachments=False)

        await run.each(
            urls,
            load,
            save,
            enough=lambda: max_new is not None and run.counts["scraped"] >= max_new,
        )
    return SiteIngestSummary(
        scraped=run.counts["scraped"],
        unchanged=run.counts["unchanged"],
        skipped=run.counts["skipped"],
        failed=run.counts["failed"],
    )
