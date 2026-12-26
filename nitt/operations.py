"""The updates of the app's data, each one plain function for a command or a route to call.

Only one runs at a time, against every process that uses the database: a second one is refused
with `Conflict` before it does anything. One that stops partway leaves whole items only.
"""

from __future__ import annotations

from pydantic import BaseModel
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import SQLAlchemyError

from lynxlib.core.errors import ConfigError, LynxError, UsageError
from lynxlib.core.log import get_logger
from lynxlib.crawl import crawl_site, write_sitemap
from lynxlib.llm import Purpose
from lynxlib.retrieval.models import Chunk
from lynxlib.storage import StorageError
from lynxlib.telemetry import tracked
from nitt.app import Nitt
from nitt.ingest import IngestSummary, SiteIngestSummary, ingest_notices, ingest_site
from nitt.models import Notice, NoticeVersion, SitePage
from nitt.rules import RULES

log = get_logger("nitt.operations")

LOCK = "NITT update"
SIZE_LIMIT_MB = 500  # Supabase's free plan turns read-only above this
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
    objects_removed: int | None  # None: some were deleted, how many is not known
    storage_error: str | None = None  # set if stored files may be left
    sitemap_reset: bool = True


def _check_limit(name: str, limit: int | None) -> None:
    # To the crawl 0 means "no limit", the opposite of what a caller who passes it expects.
    if limit is not None and limit < 1:
        raise UsageError(f"{name} must be at least 1")


@tracked("nitt.crawl")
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
    _check_limit("max_pages", max_pages)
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
    _check_limit("max_new", max_new)
    async with nitt.deps.db.exclusive(LOCK):
        return await ingest_site(nitt, max_new=max_new, redo_scans=redo_scans)


async def refresh(
    nitt: Nitt, *, max_pages: int | None = None, redo_scans: bool = False
) -> RefreshSummary:
    """Crawl, then ingest the pages, then the notices, stopping at the first that raises.
    `max_pages` limits the new pages crawled and stored, not the notices."""
    _check_limit("max_pages", max_pages)
    async with nitt.deps.db.exclusive(LOCK):
        found = await _crawl(nitt, max_pages)
        pages = await ingest_site(nitt, max_new=max_pages, redo_scans=redo_scans)
        notices = await ingest_notices(nitt, redo_scans=redo_scans)
    return RefreshSummary(crawl=found, pages=pages, notices=notices)


async def sizes(nitt: Nitt) -> dict[str, int]:
    """How much is stored, for monitoring."""
    counts = await stored_counts(nitt)
    async with nitt.deps.db.read() as s:
        size = await s.scalar(text("SELECT pg_database_size(current_database()) / 1048576"))
    return {**counts, "database_mb": size or 0, "database_limit_mb": SIZE_LIMIT_MB}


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


@tracked("nitt.flush")
async def flush(nitt: Nitt) -> FlushSummary:
    """Delete the notices, pages, chunks and their stored files, and empty the sitemap.

    The database is cleared even if the rest fails: `sitemap_reset` and `storage_error` say what
    did. One that is interrupted leaves at worst stored files, which the next one deletes.
    """
    async with nitt.deps.db.exclusive(LOCK):
        async with nitt.deps.db.session() as s, s.begin():
            await nitt.corpus.clear(s)  # also raises the version, so cached answers go
            for model in TABLES[1:]:
                await s.execute(delete(model))
        # Before the files: a sitemap left behind would bring the old pages back.
        emptied = _empty_sitemap(nitt)
        removed, error = await _delete_files(nitt)
    return FlushSummary(
        tables_cleared=[model.__tablename__ for model in TABLES],
        objects_removed=removed,
        storage_error=error,
        sitemap_reset=emptied,
    )


def _empty_sitemap(nitt: Nitt) -> bool:
    try:
        write_sitemap(nitt.settings.nitt_sitemap_path, [])
    except OSError as exc:
        log.warning(
            "flush.sitemap_left",
            "Could not empty the sitemap",
            error=type(exc).__name__,
            errno=exc.errno,
            file=exc.filename,
        )
        return False
    return True


async def _delete_files(nitt: Nitt) -> tuple[int | None, str | None]:
    """How many stored files were deleted, and why not all of them were."""
    keys: list[str] = []
    listed = False
    try:
        for prefix in FLUSHED_PREFIXES:
            keys += await nitt.store.list_keys(prefix)
        listed = True
        await nitt.store.delete(keys)
    except (StorageError, ConfigError) as exc:  # their messages hold no provider text
        log.warning("flush.files_left", "Could not delete the stored files", reason=exc.message)
        return None if listed else 0, exc.message
    return len(keys), None


@tracked("nitt.reembed")
async def reembed(nitt: Nitt) -> int:
    """Embed again what another model embedded; return how many chunks. A run that stops keeps
    what it did, and the next one goes on from there."""
    async with nitt.deps.db.exclusive(LOCK):
        nitt.deps.llm.ensure_ready(Purpose.EMBEDDING)
        before = await nitt.corpus.version()  # raised with every batch that is stored
        try:
            changed = await nitt.corpus.reembed()
        except (LynxError, SQLAlchemyError, OSError):  # not an interrupt, which should not wait
            try:
                if await nitt.corpus.version() != before:
                    await nitt.corpus.reindex()
            except (SQLAlchemyError, OSError) as exc:  # why the run stopped is what to raise
                _log_no_index(exc)
            raise
        if changed:
            try:
                await nitt.corpus.reindex()
            except (SQLAlchemyError, OSError) as exc:
                _log_no_index(exc)
                raise LynxError(
                    "The embedding was stored and searches stay correct, "
                    "but the vector index could not be rebuilt"
                ) from exc
        return changed


def _log_no_index(exc: Exception) -> None:
    log.warning(
        "reembed.index_not_rebuilt",
        "The embedding is stored and searches stay correct; the index was not rebuilt",
        error=type(exc).__name__,
    )
