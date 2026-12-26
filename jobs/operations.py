"""Every operation of the app, each one plain function for a command or a route to call."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select, text, true
from sqlalchemy.exc import SQLAlchemyError

from jobs import claude_queue, query
from jobs.app import Jobs
from jobs.discover import Found, discover, read_urls
from jobs.formatter import count_waiting
from jobs.http import open_http
from jobs.index import max_age
from jobs.models import JOBS, Job
from jobs.registry import read_boards, sync_boards, write_boards
from jobs.settings import JobSettings
from lynxlib.alerts import saved
from lynxlib.alerts.schedule import notification_status
from lynxlib.core.log import get_logger
from lynxlib.db import Database
from lynxlib.records.changes import recent_changes, record_changes
from lynxlib.registry.models import Site
from lynxlib.review.models import ReviewItem
from lynxlib.scripts.models import ScrapeRun, ScraperVersion
from lynxlib.search import local
from lynxlib.search.local_sync import serve_local

log = get_logger("jobs.operations")

CHANGES_WAIT_S = 2.0  # a job is shown without its changes when the database takes longer
SIZE_LIMIT_MB = 500  # Supabase's free plan turns read-only above this

# --- serving --------------------------------------------------------------------------------------


@asynccontextmanager
async def serve(jobs: Jobs) -> AsyncIterator[None]:
    """Keep the search index fresh while the server runs."""
    deps, settings = jobs.deps, jobs.settings
    async with serve_local(
        jobs.index,
        deps.db,
        jobs.source,
        deps.clock,
        every_s=settings.jobs_index_sync_s,
        max_age=max_age(settings),
    ):
        yield


# --- search: from the local index, so plain functions for threads ---------------------------------


def search(
    jobs: Jobs, q: str, filters: Mapping[str, Any], *, sort: str, limit: int | None, offset: int
) -> local.LocalPage:
    size = min(limit or jobs.settings.jobs_page_size, jobs.settings.jobs_max_page_size)
    page = local.search(jobs.index, q, filters, sort=sort, limit=size, offset=offset)
    log.info(  # not what was searched for: that is nobody's business
        "jobs.searched",
        "Searched",
        results=page.total,
        words=bool(q.strip()),
        filters=sum(value not in (None, "", [], ()) for value in filters.values()),
        offset=offset,
        took_ms=page.took_ms,
    )
    return page


async def sizes(jobs: Jobs) -> dict[str, float | None]:
    """What the search shows, for monitoring: from the index alone, not the database."""
    found = await asyncio.to_thread(query.stats, jobs.index)
    synced = found["synced_at"]
    age = jobs.deps.clock.now() - datetime.fromisoformat(synced) if synced else None
    return {
        "jobs": found["jobs"],
        "companies": found["companies"],
        "added_today": found["added_today"],
        "index_age_s": None if age is None else round(age.total_seconds()),
    }


async def backlog(db: Database) -> dict[str, float | None]:
    """The worker's queue and the size of the database, for monitoring."""
    async with db.read() as s:
        size = await s.scalar(text("SELECT pg_database_size(current_database()) / 1048576"))
    return {
        "waiting_texts": await count_waiting(db),
        "database_mb": size,
        "database_limit_mb": SIZE_LIMIT_MB,
    }


async def get_job(jobs: Jobs, job_id: str) -> dict[str, Any]:
    """A job in full. The database adds only its changes: without it they are left out."""
    job = await asyncio.to_thread(query.get_job, jobs.index, job_id)
    job["changes"] = []
    try:
        async with asyncio.timeout(CHANGES_WAIT_S):
            job["changes"] = await record_changes(jobs.deps.db, JOBS, job["id"])
    except (OSError, SQLAlchemyError) as exc:  # a TimeoutError is an OSError
        log.warning("jobs.changes_unread", "Could not read changes", error=type(exc).__name__)
    return job


# --- the sites and what changed -------------------------------------------------------------------


async def changes(
    db: Database, *, kind: str | None, site: str | None, since: datetime | None, limit: int
) -> list[dict[str, Any]]:
    if since and since.tzinfo is None:
        since = since.replace(tzinfo=UTC)
    rows = await recent_changes(
        db,
        JOBS,
        columns=("title", "company", "url"),
        change=kind,
        site=site,
        since=since,
        limit=limit,
    )
    return [{"job_id": row.pop("record_id"), **row} for row in rows]


async def list_sites(db: Database) -> list[dict[str, Any]]:
    active = (
        select(func.count())
        .where(Job.site_id == Site.id, Job.is_active.is_(True))
        .scalar_subquery()
    )
    review = select(ReviewItem.id).where(ReviewItem.site_id == Site.id, ReviewItem.status == "open")
    statement = select(
        Site.id,
        Site.slug,
        Site.name,
        Site.url,
        Site.status,
        Site.browser_mode,
        Site.scrape_interval_hours.label("interval_hours"),
        Site.last_good_count,
        Site.last_run_at,
        Site.next_run_at,
        active.label("active_jobs"),
        review.exists().label("needs_review"),
    ).order_by(Site.slug)
    async with db.read() as s:
        return [dict(row) for row in (await s.execute(statement)).mappings()]


async def list_scrapers(db: Database) -> list[dict[str, Any]]:
    """Every version of every script, without the script itself."""
    last = (
        select(ScrapeRun.status, ScrapeRun.started_at)
        .where(ScrapeRun.scraper_version_id == ScraperVersion.id)
        .order_by(ScrapeRun.started_at.desc(), ScrapeRun.id.desc())
        .limit(1)
        .lateral("last_run")
    )
    statement = (
        select(
            ScraperVersion.id,
            Site.slug.label("site"),
            ScraperVersion.version,
            ScraperVersion.status,
            ScraperVersion.strategy,
            ScraperVersion.origin,
            ScraperVersion.created_at,
            last.c.status.label("last_run_status"),
            last.c.started_at.label("last_run_at"),
        )
        .select_from(ScraperVersion)
        .join(Site, Site.id == ScraperVersion.site_id)
        .outerjoin(last, true())
        .order_by(Site.slug, ScraperVersion.version.desc())
    )
    async with db.read() as s:
        return [dict(row) for row in (await s.execute(statement)).mappings()]


# --- trackers: the library's saved searches, under the names of docs/jobs-api.md ------------------

_FILTER_OF = {
    "company": "company",
    "location": "location",
    "job_type": "job_type",
    "experience_level": "experience_level",
    "skills": "skills_all",
    "min_salary": "min_salary",
    "remote": "remote",
}
_FLAGS = ("active", "email_enabled", "inapp_enabled")


def _tracker(row: Mapping[str, Any]) -> dict[str, Any]:
    filters = {name: row["filters"].get(of) for name, of in _FILTER_OF.items()}
    return {
        "id": row["id"],
        "role_keywords": row["title_words"],
        **filters,
        "skills": filters["skills"] or [],
        **{name: row[name] for name in (*_FLAGS, "created_at")},
    }


def _as_saved(given: Mapping[str, Any], kept: Mapping[str, Any]) -> dict[str, Any]:
    """The fields sent, as a saved search; `kept` are the filters it has so far."""
    data = {name: given[name] for name in _FLAGS if name in given}
    if "role_keywords" in given:
        data["title_words"] = given["role_keywords"]
    if sent := {of: given[name] for name, of in _FILTER_OF.items() if name in given}:
        data["filters"] = {**kept, **sent}
    return data


async def list_trackers(jobs: Jobs, user_id: int) -> list[dict[str, Any]]:
    return [_tracker(row) for row in await saved.list_saved(jobs.deps.db, user_id)]


async def create_tracker(jobs: Jobs, user_id: int, given: Mapping[str, Any]) -> dict[str, Any]:
    """New ones notify on the website and by mail, unless told otherwise."""
    deps = jobs.deps
    data = _as_saved({"inapp_enabled": True, **given}, {})
    return _tracker(
        await saved.create_saved(deps.db, query.FILTERS, deps.clock, deps.settings, user_id, data)
    )


async def update_tracker(
    jobs: Jobs, user_id: int, tracker_id: int, given: Mapping[str, Any]
) -> dict[str, Any]:
    """Change the fields sent; one sent as null is cleared."""
    db = jobs.deps.db
    mine = await saved.list_saved(db, user_id)
    kept: Mapping[str, Any] = next((row["filters"] for row in mine if row["id"] == tracker_id), {})
    data = _as_saved(given, kept)
    return _tracker(await saved.update_saved(db, query.FILTERS, user_id, tracker_id, data))


async def delete_tracker(jobs: Jobs, user_id: int, tracker_id: int) -> None:
    await saved.delete_saved(jobs.deps.db, user_id, tracker_id)


async def notifications(jobs: Jobs, user_id: int) -> dict[str, Any]:
    deps = jobs.deps
    status = await notification_status(deps.db, deps.clock, deps.settings, user_id)
    if last := status["last_digest"]:
        last["job_count"] = last.pop("record_count")
    return status


# --- for operators --------------------------------------------------------------------------------

_TOTALS = text("""
    SELECT
        (SELECT count(*) FROM sites WHERE status = 'active') AS boards,
        (SELECT count(*) FROM sites WHERE status = 'active'
            AND (next_run_at IS NULL OR next_run_at <= :now)) AS boards_due,
        (SELECT count(*) FROM jobs WHERE is_active) AS jobs,
        (SELECT count(*) FROM job_texts WHERE state = 'pending') AS texts_to_format,
        (SELECT count(*) FROM job_texts WHERE state = 'done') AS texts_formatted,
        (SELECT count(*) FROM job_texts WHERE state = 'failed') AS texts_failed,
        (SELECT count(*) FROM llm_usage WHERE created_at > :since) AS model_calls_last_24h,
        (SELECT coalesce(sum(input_tokens), 0) FROM llm_usage
            WHERE created_at > :since) AS input_tokens_last_24h,
        (SELECT coalesce(sum(output_tokens), 0) FROM llm_usage
            WHERE created_at > :since) AS output_tokens_last_24h,
        pg_database_size(current_database()) / 1048576 AS database_mb
""")
_LAST_DAY = text("""
    SELECT status, coalesce(method, '-') AS method, count(*) AS boards,
        sum(records_total) AS found, sum(added) AS added
    FROM scrape_runs WHERE started_at > :since GROUP BY 1, 2 ORDER BY 3 DESC
""")


async def status(jobs: Jobs) -> tuple[dict[str, int], list[dict[str, Any]]]:
    """The totals, and the last day's runs by status and method."""
    db, now = jobs.deps.db, jobs.deps.clock.now()
    waiting = (await claude_queue.list_sites(db, "waiting", 1))["counts"]["waiting"]
    async with db.read() as s:
        since = now - timedelta(days=1)
        totals = dict((await s.execute(_TOTALS, {"now": now, "since": since})).mappings().one())
        runs = await s.execute(_LAST_DAY, {"since": since})
        return {**totals, "waiting_for_claude": waiting}, [dict(r) for r in runs.mappings()]


async def import_boards(jobs: Jobs) -> dict[str, Any]:
    rows = read_boards(jobs.settings.jobs_boards_file)
    await sync_boards(
        jobs.deps.db,
        rows,
        now=jobs.deps.clock.now(),
        interval_hours=jobs.settings.jobs_interval_hours,
    )
    return {"boards": len(rows)}


async def discover_boards(
    paths: Sequence[Path],
    settings: JobSettings,
    connect: Callable[[JobSettings], Any] = open_http,
) -> Found:
    """Add boards to the boards file. It needs no database."""
    path = settings.jobs_boards_file
    listed = read_boards(path) if path.exists() else []
    http = connect(settings)
    try:
        found = await discover(read_urls(paths), listed, http, settings)
    finally:
        await http.aclose()
    write_boards(path, [*listed, *found.rows])
    return found
