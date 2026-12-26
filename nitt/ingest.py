"""Fetching the institute's notices and pages, and storing what is new or changed.

A document's change hash covers what its text is made of, as read locally for free: an unchanged
one is neither converted nor embedded, and rows of the earlier backend count as unchanged.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections import Counter, deque
from collections.abc import AsyncIterator, Awaitable, Callable, Container, Iterable
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import unquote

from pydantic import BaseModel
from sqlalchemy import Update, select, update

from lynxlib.core.errors import (
    ConfigError,
    LLMAuthError,
    LLMCallError,
    LLMDisabledError,
    LLMQuotaError,
    LynxError,
    ServiceUnavailable,
)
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
from lynxlib.llm import Purpose
from lynxlib.retrieval import EmbeddedChunk
from lynxlib.storage import ObjectTooLargeError, StorageError
from lynxlib.telemetry import tracked
from nitt.app import Nitt
from nitt.models import Notice, NoticeVersion, SitePage
from nitt.parse import attachment_links, notice_heading, notice_links
from nitt.rules import (
    CLUTTER,
    CONTENT,
    NOTICES_URL,
    PREVIOUS_NOTICES_URL,
    is_dead_page,
    is_recent_notice,
)
from nitt.timetables import spell_out

log = get_logger("nitt.ingest")

WORKERS = 6
PROGRESS_EVERY = 10
INCOMPLETE = "incomplete:"  # before the hash of a document that still needs converting
GIVE_UP_AFTER = 3  # runs in which a document could not be read, until `redo_scans` asks again
# This many items in a row failing on a model call end the run: a used-up quota is not always
# worded so that it can be told from a passing error, and each further item costs a conversion.
MODEL_FAILURES_IN_A_ROW = 5
_HTML_TYPES = ("text/html", "application/xhtml+xml")
_HTML_TAG = re.compile(rb"<(!doctype html|html|head|body)\b", re.IGNORECASE)
_LIST_URLS = frozenset({NOTICES_URL, PREVIOUS_NOTICES_URL})
# No later item would fare better.
_STOPS = (LLMDisabledError, LLMAuthError, LLMQuotaError, ConfigError, StorageError)

# The last step of an item, in the database: it says what became of the item.
type Store = Callable[[], Awaitable[str]]


def _previous_notices(fetcher: Fetcher) -> list[str]:
    """The recent notices of the previous list. The current ones do not depend on it."""
    try:
        listing = _get(fetcher, PREVIOUS_NOTICES_URL).text
    except FetchError as e:
        log.warning("ingest.no_previous_notices", "Previous notices not read", error=str(e))
        return []
    return [url for url in notice_links(listing) if is_recent_notice(url)]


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


def _looks_like_html(content: bytes) -> bool:
    """For a body sent without a type: it starts with markup that only a page has."""
    start = content[:1024].removeprefix(b"\xef\xbb\xbf").lstrip()
    return start.startswith(b"<") and _HTML_TAG.search(start) is not None


def _download(nitt: Nitt, fetcher: Fetcher, url: str, *, attachments: bool) -> _Download:
    """Fetch and read one document. Runs in a worker thread."""
    settings = nitt.deps.settings
    response = _get(fetcher, url)
    if response.content.startswith(b"%PDF") or response.content_type == "application/pdf":
        min_chars = settings.pdf_min_chars_per_page
        doc = read_pdf(response.content, url, min_chars_per_page=min_chars, find_unread=True)
        return _Download((doc,), response.content, "pdf")
    kind = response.content_type
    if kind not in _HTML_TYPES and (kind or not _looks_like_html(response.content)):
        raise DocumentError(f"Neither HTML nor PDF ({kind or 'no content type'}) at {url}")
    if b"\0" in response.content[:1024]:  # a Word file, say, sent as a page: it reads as garbage
        raise DocumentError(f"Not the text of a page at {url}")
    html = response.text
    if is_dead_page(html):
        raise DocumentError(f"The site says there is no page at {url}")
    doc = read_html(
        html, url, selector=CONTENT, min_chars=settings.html_min_chars, leave_out=CLUTTER
    )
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
            read[url] = read_pdf(content, url, min_chars_per_page=min_chars, find_unread=True)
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


def _converted_key(doc: Document, max_pages: int = 0) -> str:
    # A scan goes by its file, and by the page cap it was read under, so that lifting the cap reads
    # it whole. A page to render goes by its address too: pages built by JavaScript can have the
    # same local text.
    if doc.convert == "render":
        parts: tuple[str, ...] = (doc.url, "\n", doc.fingerprint)
    else:
        parts = (doc.fingerprint,)
        if doc.convert == "ocr_pages":
            parts += ("\nunread pages",)
        if max_pages:
            parts += (f"\nfirst {max_pages} pages",)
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
        self.refused: set[str] = set()  # conversions that could not read their document
        self.converting: set[asyncio.Task[Reading]] = set()
        self.turns: dict[str, asyncio.Lock] = {}  # by conversion
        self.stopping = False  # an item met an error that ends the run
        self.ended = False

    def now(self) -> datetime:
        return self.nitt.deps.clock.now().replace(tzinfo=None)  # stored times are naive UTC

    async def _converted(self, doc: Document) -> Reading:
        """Stored once converted, so that no later failure pays for it again. A document that
        could not be read in `GIVE_UP_AFTER` runs is not sent again."""
        if doc.convert is None:
            return Reading(doc.text, complete=True)
        # A task of its own, which outlives the item: `finish_conversions` waits for it.
        task = asyncio.create_task(self._convert(doc))
        self.converting.add(task)
        task.add_done_callback(self.converting.discard)
        return await asyncio.shield(task)

    async def finish_conversions(self) -> None:
        """After an error that ends the run: let what was sent be stored, as it is paid for."""
        self.ended = True
        if self.converting:
            log.info("ingest.finishing", "Waiting for conversions", running=len(self.converting))
            await asyncio.gather(*self.converting, return_exceptions=True)

    async def _convert(self, doc: Document) -> Reading:
        key = _converted_key(doc, self.nitt.deps.settings.firecrawl_max_pages)
        # Items that share a document take turns, so that the later one finds it converted.
        async with self.turns.setdefault(key, asyncio.Lock()):
            return await self._convert_once(doc, key)

    async def _convert_once(self, doc: Document, key: str) -> Reading:
        if key in self.refused:  # once a run, however many items share the document
            return Reading(doc.text, complete=False)
        # A conversion of the whole document serves under a cap too.
        saved = await self.nitt.store.get(_converted_key(doc))
        if saved is None and key != _converted_key(doc):
            saved = await self.nitt.store.get(key)
        if saved is not None:
            return Reading(saved.decode("utf-8", errors="replace"), complete=True)
        tally = f"{key.removesuffix('.md')}.failures"
        failures = int(await self.nitt.store.get(tally) or 0)
        if failures >= GIVE_UP_AFTER and not self.redo_scans:
            return Reading(doc.text, complete=False)
        if self.ended:  # nobody waits for this one, and it is not paid for yet
            return Reading(doc.text, complete=False)
        reading = await self.converter.read(doc)
        if reading.complete:
            await self.nitt.store.put(key, reading.text, "text/markdown; charset=utf-8")
        elif reading.unreadable:
            self.refused.add(key)
            await self.nitt.store.put(tally, str(failures + 1), "text/plain")
            if failures + 1 >= GIVE_UP_AFTER:
                log.warning(
                    "ingest.conversion_given_up",
                    "Given up converting a document; a run with --redo-scans asks again",
                    url=doc.url,
                )
        return reading

    async def text_of(self, download: _Download, stored: str | None) -> tuple[str, str] | None:
        """The hash to store and the text, or None if the row is to stay as it is. With
        `redo_scans`, a document that holds a scan is read again, changed or not."""
        hash_ = download.hash
        scanned = any(doc.convert in ("ocr", "ocr_pages") for doc in download.docs)
        if stored == hash_ and not (self.redo_scans and scanned):
            return None
        readings: dict[Document, Reading] = {}
        for doc in download.docs:
            if doc not in readings:
                readings[doc] = await self._converted(doc)
        complete = all(reading.complete for reading in readings.values())
        if not complete and stored == hash_:
            return None  # a complete row is not replaced by less
        text = "\n".join(readings[doc].text for doc in download.docs)
        return (hash_ if complete else INCOMPLETE + hash_), text

    async def chunks(
        self, heading: str, text: str, title: str, *, reuse: tuple[str, int] | None
    ) -> list[EmbeddedChunk]:
        """The text's chunks. An item with no text yet, such as a scan not yet converted, is
        stored under its heading if it has a title, so that it is among the latest ones."""
        corpus = self.nitt.corpus
        chunks = await corpus.embed(heading, spell_out(text), reuse=reuse)
        if chunks or not title.strip():
            return chunks
        return await corpus.embed("", heading, reuse=reuse)

    def unchanged(self, row_id: int) -> Store:
        async def store() -> str:
            self.unchanged_ids.append(row_id)
            return "unchanged"

        return store

    async def write(self, statement: Update) -> None:
        async with self.nitt.deps.db.session() as s, s.begin():
            await s.execute(statement)

    async def each[T](
        self,
        items: list[T],
        load: Callable[[T], _Download],
        prepare: Callable[[T, _Download], Awaitable[Store]],
        *,
        enough: Callable[[int], bool] = lambda _running: False,
    ) -> None:
        """`prepare` a few items at once, and store them one at a time in their order, so that
        the rows, their ids and the order of errors are as if each had been handled alone.

        `enough` is asked before an item is started, with the number of those not yet stored.
        """
        at_once = self.nitt.settings.nitt_ingest_at_once
        window: deque[tuple[T, asyncio.Task[Store]]] = deque()
        done = model_failures = 0

        async def start(item: T, download: asyncio.Future[_Download]) -> Store:
            try:
                return await prepare(item, download.result())
            except ObjectTooLargeError:  # one file's fault, unlike other storage errors
                raise
            except _STOPS:
                self.stopping = True
                raise

        async def settle() -> None:
            """Store the first of the window, counting what became of it."""
            nonlocal done, model_failures
            item, task = window[0]
            try:
                store = await task
                self.counts[await store()] += 1
                model_failures = 0
            except ObjectTooLargeError as exc:
                await self._failed(item, exc)
            except _STOPS:
                raise
            except DisallowedError as exc:
                self.counts["skipped"] += 1
                log.warning("ingest.left_out", "Left out a link", reason=exc.message)
            except Exception as exc:
                await self._failed(item, exc)
                if isinstance(exc, LLMCallError):
                    model_failures += 1
                    if model_failures >= MODEL_FAILURES_IN_A_ROW:
                        raise
            window.popleft()
            done += 1
            if done % PROGRESS_EVERY == 0:
                log.info("ingest.progress", "Ingesting", done=done, total=len(items))

        try:
            # Closing drops the downloads that have not started.
            async with aclosing(prefetch(items, load, workers=WORKERS)) as loaded:
                async for item, download in loaded:
                    # Also until an item that is listed twice was stored the first time.
                    while window and (
                        enough(len(window)) or any(item == other for other, _ in window)
                    ):
                        await settle()
                    if self.stopping or enough(0):
                        break
                    window.append((item, asyncio.create_task(start(item, download))))
                    while len(window) >= at_once:
                        await settle()
                while window:
                    await settle()
        except Exception:
            await self._drop(task for _, task in window)
            await self.finish_conversions()
            raise
        finally:
            await self._drop([*(task for _, task in window), *self.converting])

    async def _drop(self, tasks: Iterable[asyncio.Task[Any]]) -> None:
        running = list(tasks)
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)

    async def _failed(self, item: object, exc: Exception) -> None:
        """Count and log an item that failed; end the run if the database is what is gone."""
        self.counts["failed"] += 1
        message = "Could not ingest; the next run tries again"
        if isinstance(exc, LynxError):
            log.warning("ingest.failed", message, item=item, reason=exc.message)
        else:
            log.error("ingest.failed", message, item=item, exc_info=exc)
        try:
            async with self.nitt.deps.db.read() as s:
                await s.execute(select(1))
        except Exception as gone:  # every further item would be paid for and then lost
            raise ServiceUnavailable("The database is unavailable; the run was stopped") from gone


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
    nitt.deps.llm.ensure_ready(Purpose.EMBEDDING)  # a missing setting costs nothing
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


@tracked("nitt.notices")
async def ingest_notices(nitt: Nitt, *, redo_scans: bool = False) -> IngestSummary:
    """Fetch the notice list and every notice on it, then the recent ones of the previous list
    that are not stored whole yet. `redo_scans` also reads unchanged notices
    with a scan again (for credits, unless a conversion is stored) and tries given-up ones."""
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

        if links:
            # A notice that left the current list is final: once it is stored, it is left alone.
            links += [
                url
                for url in await asyncio.to_thread(_previous_notices, run.fetcher)
                if url not in links
                and (redo_scans or url not in known or known[url][1].startswith(INCOMPLETE))
            ]

        async def says_the_same(notice_id: int, number: int, text: str) -> bool:
            query = select(NoticeVersion.text).where(
                NoticeVersion.notice_id == notice_id, NoticeVersion.version_no == number
            )
            async with nitt.deps.db.read() as s:
                stored = await s.scalar(query)
            # As the change hash compares: case and spacing alone are no new text.
            return stored is not None and content_hash(stored) == content_hash(text)

        async def prepare(url: str, download: _Download) -> Store:
            notice_id, stored, versions = known.get(url, (None, None, 0))
            read = await run.text_of(download, stored)
            # The same document read again: done over only if that gave other text.
            if (
                read is not None
                and notice_id is not None
                and read[0] == stored
                and await says_the_same(notice_id, versions, read[1])
            ):
                read = None
            if read is None:
                assert notice_id is not None
                return run.unchanged(notice_id)
            hash_, text = read
            completes = stored == INCOMPLETE + download.hash  # the same document, now converted
            title = download.docs[0].title or first_line(text) or title_from_url(url)
            issued = find_date(text)
            key = f"notices/{download.hash}.{download.ext}"
            await nitt.store.put(key, download.raw)
            chunks = await run.chunks(
                notice_heading(title, issued),
                text,
                title,
                reuse=None if notice_id is None else ("notices", notice_id),
            )

            async def store() -> str:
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

            return store

        def load(url: str) -> _Download:
            return _download(nitt, run.fetcher, url, attachments=True)

        await run.each(links, load, prepare)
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


def _page_key(url: str) -> str:
    """The same for all spellings of a page's address: the site's differ in case, in a "/" at the
    end and in quoting, and all give the same page."""
    return unquote(url).rstrip("/").lower()


def _one_spelling(urls: list[str], known: Container[str]) -> list[str]:
    """Without the other spellings of a page's address than the one it is stored under, else the
    first."""
    chosen: dict[str, str] = {}
    for url in urls:
        key = _page_key(url)
        if key not in chosen or (url in known and chosen[key] not in known):
            chosen[key] = url
    return [url for url in urls if chosen[_page_key(url)] == url]


@tracked("nitt.pages")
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
        threshold = nitt.deps.settings.crawl_threshold
        urls = _one_spelling([e["url"] for e in entries if _wanted(e, threshold)], known)
        if max_new is not None:
            entries = [e for e in entries if e["url"] not in known]
            urls = [url for url in urls if url not in known]
        run.counts["skipped"] = len(entries) - len(urls)

        async def prepare(url: str, download: _Download) -> Store:
            page_id, stored = known.get(url, (None, None))
            read = await run.text_of(download, stored)
            # A page is one document: while it cannot be converted there is nothing new.
            if read is None or read[0] == stored == INCOMPLETE + download.hash:
                assert page_id is not None
                return run.unchanged(page_id)
            hash_, text = read
            title = download.docs[0].title or url
            key = f"pages/{hashlib.sha256(url.encode()).hexdigest()[:16]}.{download.ext}"
            await nitt.store.put(key, download.raw)
            chunks = await run.chunks(
                title,
                text,
                download.docs[0].title,  # not the address that stands in for it
                reuse=None if page_id is None else ("site_pages", page_id),
            )

            async def store() -> str:
                async with nitt.deps.db.session() as s, s.begin():
                    if page_id is None:
                        page = SitePage(url=url)
                        s.add(page)
                    else:
                        page = await s.get_one(SitePage, page_id)
                    page.title, page.snapshot_key, page.content_hash = title, key, hash_
                    page.content_type = download.ext
                    page.last_scraped_at = run.now()
                    await s.flush()
                    await nitt.corpus.replace(s, "site_pages", page.id, chunks)
                known[url] = (page.id, hash_)
                return "scraped"

            return store

        def load(url: str) -> _Download:
            return _download(nitt, run.fetcher, url, attachments=False)

        await run.each(
            urls,
            load,
            prepare,
            # Those being prepared count too: none is paid for and then not wanted.
            enough=lambda running: (
                max_new is not None and run.counts["scraped"] + running >= max_new
            ),
        )
    return SiteIngestSummary(
        scraped=run.counts["scraped"],
        unchanged=run.counts["unchanged"],
        skipped=run.counts["skipped"],
        failed=run.counts["failed"],
    )
