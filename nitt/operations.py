"""The updates of the app's data, each one plain function for a command or a route to call.

Only one runs at a time, against every process that uses the database: a second one is refused
with `Conflict` before it does anything. One that stops partway leaves whole items only.
"""

from __future__ import annotations

from pydantic import BaseModel
from sqlalchemy import delete, func, select

from lynxlib.core.errors import ConfigError, LynxError
from lynxlib.core.log import get_logger
from lynxlib.crawl import crawl_site, write_sitemap
from lynxlib.retrieval.models import Chunk
from lynxlib.storage import StorageError
from nitt.app import Nitt
from nitt.ingest import IngestSummary, SiteIngestSummary, ingest_notices, ingest_site
from nitt.models import Notice, NoticeVersion, SitePage
from nitt.rules import RULES

log = get_logger("nitt.operations")

LOCK = "NITT update"
TABLES = (Chunk, NoticeVersion, Notice, SitePage)  # children before parents
# Not converted/: those conversions were paid for, and go by their content.
FLUSHED_PREFIXES = ("notices/", "pages/")


class CrawlSummary(BaseModel):
    pages_found: int  # the whole sitemap


class RefreshSummary(BaseModel):
    crawl: CrawlSummary
    pages: SiteIngestSummary
    notices: IngestSummary


class FlushSummary(BaseModel):
    tables_cleared: list[str]
    objects_removed: int
    storage_error: str | None = None  # set if stored files may be left
    sitemap_reset: bool = True


async def _crawl(nitt: Nitt, max_pages: int | None) -> CrawlSummary:
    result = await crawl_site(
        RULES,
        nitt.deps.settings,
        nitt.settings.nitt_sitemap_path,
        max_pages=None if max_pages is None else 0,  # only the new pages are limited then
        max_new_pages=max_pages or 0,
    )
    return CrawlSummary(pages_found=len(result.pages))


async def crawl(nitt: Nitt, *, max_pages: int | None = None) -> CrawlSummary:
    """Add the site's new pages to the sitemap; `max_pages` limits how many."""
    async with nitt.deps.db.exclusive(LOCK):
        return await _crawl(nitt, max_pages)


async def update_notices(nitt: Nitt, *, redo_scans: bool = False) -> IngestSummary:
    """`ingest_notices`, as the only update running."""
    async with nitt.deps.db.exclusive(LOCK):
        return await ingest_notices(nitt, redo_scans=redo_scans)


async def update_site(
    nitt: Nitt, *, max_new: int | None = None, redo_scans: bool = False
) -> SiteIngestSummary:
    """`ingest_site`, as the only update running."""
    async with nitt.deps.db.exclusive(LOCK):
        return await ingest_site(nitt, max_new=max_new, redo_scans=redo_scans)


async def refresh(
    nitt: Nitt, *, max_pages: int | None = None, redo_scans: bool = False
) -> RefreshSummary:
    """Crawl, then ingest the pages, then the notices, stopping at the first that raises.
    `max_pages` limits the new pages crawled and stored, not the notices."""
    async with nitt.deps.db.exclusive(LOCK):
        found = await _crawl(nitt, max_pages)
        pages = await ingest_site(nitt, max_new=max_pages, redo_scans=redo_scans)
        notices = await ingest_notices(nitt, redo_scans=redo_scans)
    return RefreshSummary(crawl=found, pages=pages, notices=notices)


async def stored_counts(nitt: Nitt) -> dict[str, int]:
    """The rows that a flush would delete, by table."""
    async with nitt.deps.db.read() as s:
        counts = {}
        for model in TABLES:
            query = select(func.count()).select_from(model)
            if model is Chunk:
                query = query.where(Chunk.source.in_(("notices", "site_pages")))
            counts[model.__tablename__] = await s.scalar(query) or 0
    return counts


async def _delete_files(nitt: Nitt) -> int:
    keys = [key for prefix in FLUSHED_PREFIXES for key in await nitt.store.list_keys(prefix)]
    await nitt.store.delete(keys)
    return len(keys)


async def flush(nitt: Nitt) -> FlushSummary:
    """Delete the notices, pages, chunks and their stored files, and empty the sitemap.

    The database is cleared even if the files cannot be deleted; `storage_error` then says why.
    """
    async with nitt.deps.db.exclusive(LOCK):
        async with nitt.deps.db.session() as s, s.begin():
            await nitt.corpus.clear(s)  # also raises the version, so cached answers go
            for model in TABLES[1:]:
                await s.execute(delete(model))
        removed, error = 0, None
        try:
            removed = await _delete_files(nitt)
        except (StorageError, ConfigError) as exc:  # their messages hold no provider text
            error = exc.message
            log.warning("flush.files_left", "Could not delete the stored files", reason=error)
        write_sitemap(nitt.settings.nitt_sitemap_path, [])
    return FlushSummary(
        tables_cleared=[model.__tablename__ for model in TABLES],
        objects_removed=removed,
        storage_error=error,
    )


async def reembed(nitt: Nitt) -> int:
    """Embed again what another model embedded; return how many chunks. A run that stops keeps
    what it did, and the next one goes on from there."""
    async with nitt.deps.db.exclusive(LOCK):
        nitt.deps.llm.ensure_ready()
        before = await nitt.corpus.version()  # raised with every batch that is stored
        try:
            changed = await nitt.corpus.reembed()
        except LynxError:  # not an interrupt, which is not to wait for an index
            if await nitt.corpus.version() != before:
                await nitt.corpus.reindex()
            raise
        if changed:
            await nitt.corpus.reindex()
        return changed
