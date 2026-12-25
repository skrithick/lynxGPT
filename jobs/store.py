"""Saving what a run read: a few statements, however many sites and jobs are in the batch."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Text, any_, case, column, delete, exists, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.ext.asyncio import AsyncSession

from jobs.listing import Known
from jobs.models import JOBS, Job, JobChange, JobSite, JobText
from jobs.normalize import CleanJob
from jobs.settings import JobSettings
from lynxlib.db import Database
from lynxlib.db.batch import given_rows
from lynxlib.records.batch import SiteRecords, sync_many
from lynxlib.records.settings import RecordSettings
from lynxlib.records.sync import SyncResult
from lynxlib.registry.batch import SiteOutcome, finish_sites
from lynxlib.review.models import ReviewItem
from lynxlib.review.service import open_reviews, resolve_reviews
from lynxlib.scripts.models import ScrapeRun

RUNS_KEEP_DAYS = 30  # also for the log of changes
MAX_BACKOFF_DAYS = 14
MORE_TEXTS_AFTER_H = 1
# Why a site has an open review item: no tier can read it, and Claude's try came to nothing.
UNREADABLE, NO_SCRIPT = "unreadable", "no_script"


@dataclass
class BoardState:
    """A board as the pipeline works on it; changes are written back with its result."""

    id: int
    slug: str
    company: str
    url: str
    platform: str | None = None
    config: dict[str, Any] = field(default_factory=dict)
    method: str | None = None
    fail_streak: int = 0
    last_good_count: int | None = None
    script: str | None = None  # the accepted scraper's source


@dataclass
class BoardResult:
    board: BoardState
    status: str  # "ok", "failed", "blocked" or "forfeited"
    started_at: datetime
    finished_at: datetime
    method: str | None = None  # what worked; None if nothing did
    reason: str | None = None  # each failed tier and why
    needs_claude: bool = False
    jobs: list[CleanJob] = field(default_factory=list)
    complete: bool = True  # False: jobs not in `jobs` are not counted as missing
    more_texts: bool = False  # time ran out for the job pages: come back soon for the rest
    error_type: str | None = None  # the kind of the last failure (lynxlib.core.failures)
    # filled in when saved
    added: int = 0
    updated: int = 0
    removed: int = 0


def _next_run(result: BoardResult, settings: JobSettings) -> datetime:
    """The normal interval, doubled for every failure in a row."""
    hours: float = settings.jobs_interval_hours
    if result.more_texts:
        hours = MORE_TEXTS_AFTER_H
    elif result.status != "ok":
        hours = min(hours * 2 ** min(result.board.fail_streak, 8), MAX_BACKOFF_DAYS * 24)
    return result.finished_at + timedelta(hours=hours)


def _due_for_refresh(job_id: str, day: int, every_days: int) -> bool:
    """Spreads the re-reading of known texts evenly over the days."""
    return int(job_id[:8], 16) % every_days == day % every_days


async def load_known(
    db: Database, board_ids: Iterable[int], now: datetime, settings: JobSettings
) -> dict[int, set[str]]:
    """Per board, the `ats_id`s whose page was read and is not due to be read again."""
    known: dict[int, set[str]] = {}
    day, every = now.toordinal(), settings.jobs_detail_refresh_days
    recent = now - timedelta(days=every / 2)
    place = case((Job.url.like("%.myworkday%"), Job.location))
    query = select(Job.site_id, Job.ats_id, Job.id, place, Job.first_seen_at).where(
        Job.is_active,
        or_(Job.text_hash.is_not(None), Job.no_text.is_(True)),
        Job.ats_id.is_not(None),
        Job.site_id.in_(board_ids),
    )
    async with db.read() as s:
        for board_id, ats_id, job_id, location, first_seen in await s.execute(query):
            if first_seen > recent or not _due_for_refresh(job_id, day, every):
                board = known.setdefault(board_id, Known())
                board.add(ats_id)
                if location and isinstance(board, Known):
                    board.places[ats_id] = location
    return known


def _row(job: CleanJob) -> dict[str, Any]:
    row = {name: value for name, value in asdict(job).items() if name != "body"}
    # A job seen in a list alone says nothing about its text, and what is stored stays.
    return row | {"no_text": job.no_text or (False if job.text_hash else None)}


async def save_results(
    db: Database, results: Sequence[BoardResult], settings: JobSettings, now: datetime
) -> None:
    """Store the results of many boards in one transaction, and fill in their counts."""
    jobs: dict[str, CleanJob] = {}
    for r in results:
        for job in r.jobs:
            jobs.setdefault(job.id, job)  # like the record itself, of the first board that has it

    async def add_texts(s: AsyncSession, ids: list[str]) -> None:
        texts = {j.text_hash: j.body for j in map(jobs.__getitem__, ids) if j.text_hash}
        # One parameter: a large site brings more texts than a statement may have parameters.
        listed = any_(literal(list(texts), ARRAY(Text)))
        stored = await s.scalars(select(JobText.hash).where(JobText.hash == listed))
        for known in stored:
            del texts[known]
        if texts:
            rows = given_rows(
                [column("hash", Text), column("body", Text)],
                [{"hash": h, "body": b} for h, b in sorted(texts.items())],
            )
            source = select(rows.c.hash, rows.c.body, literal(now, JobText.created_at.type))
            await s.execute(
                insert(JobText)
                .from_select(["hash", "body", "created_at"], source)
                .on_conflict_do_nothing()
            )

    async with db.session() as s, s.begin():
        counts = await sync_many(
            s,
            JOBS,
            [
                SiteRecords(
                    r.board.id, {j.id: _row(j) for j in r.jobs}, r.status == "ok" and r.complete
                )
                for r in results
            ],
            now=now,
            settings=RecordSettings(scrape_misses_to_remove=settings.jobs_misses_to_remove),
            before_write=add_texts,
        )
        await _update_sites(s, results, settings, now)
        await s.execute(insert(ScrapeRun), [_run(r, counts[r.board.id]) for r in results])
    for r in results:
        done = counts[r.board.id]
        r.added, r.updated, r.removed = done.added, done.updated, done.removed


def _run(r: BoardResult, done: SyncResult) -> dict[str, Any]:
    return {
        "site_id": r.board.id,
        "trigger": "schedule",
        "method": r.method,
        "status": "succeeded" if r.status == "ok" else "voided",
        "reason_code": None if r.status == "ok" else r.status,
        "error": r.reason,
        "records_total": len(r.jobs),
        "records_valid": len(r.jobs),
        "added": done.added,
        "updated": done.updated,
        "removed": done.removed,
        "reactivated": done.reactivated,
        "duration_ms": int((r.finished_at - r.started_at).total_seconds() * 1000),
        "started_at": r.started_at,
        "finished_at": r.finished_at,
    }


async def _update_sites(
    s: AsyncSession, results: Sequence[BoardResult], settings: JobSettings, now: datetime
) -> None:
    await finish_sites(
        s,
        [
            SiteOutcome(r.board.id, r.finished_at, _next_run(r, settings), r.board.last_good_count)
            for r in results
        ],
    )
    names = ("site_id", "platform", "config", "method", "note", "fail_streak")
    new = given_rows(
        [column(name, JobSite.__table__.c[name].type) for name in names],
        [
            {
                "site_id": r.board.id,
                "platform": r.board.platform,
                "config": r.board.config,
                "method": r.method,
                "note": r.reason,
                "fail_streak": r.board.fail_streak,
            }
            for r in results
        ],
    )
    await s.execute(
        update(JobSite)
        .where(JobSite.site_id == new.c.site_id)
        .values(
            platform=new.c.platform,
            config=new.c.config,
            method=func.coalesce(new.c.method, JobSite.method),
            note=new.c.note,
            fail_streak=new.c.fail_streak,
            # It reads again without Claude: whatever was asked or decided is over.
            claude_state=case((new.c.method != "script", None), else_=JobSite.claude_state),
        )
        .execution_options(synchronize_session=False)
    )
    if again := [r.board.id for r in results if r.method and r.method != "script"]:
        await resolve_reviews(s, again, now=now, by="scrape", note="it reads again")
    if lost := {r.board.id: r for r in results if r.needs_claude}:
        await _ask_for_claude(s, lost, settings, now)


async def _ask_for_claude(
    s: AsyncSession, lost: dict[int, BoardResult], settings: JobSettings, now: datetime
) -> None:
    """Put up each site for an admin's decision, unless one is due or made already. Claude's own
    scraper that stopped working is a new question."""
    asked = exists().where(ReviewItem.site_id == JobSite.site_id, ReviewItem.status == "open")
    query = select(JobSite.site_id, JobSite.claude_state).where(JobSite.site_id.in_(lost), ~asked)
    new = [
        site_id
        for site_id, state in await s.execute(query.with_for_update())
        if state is None or (state == "done" and lost[site_id].board.script is not None)
    ]
    state = "approved" if settings.jobs_claude_auto_send else None
    await s.execute(
        update(JobSite)
        .where(JobSite.site_id.in_(new))
        .values(claude_state=state, claude_issue=None)
    )
    if not state:
        await open_reviews(s, [(i, UNREADABLE, lost[i].reason) for i in new], now)


async def prune(db: Database, settings: JobSettings, now: datetime) -> dict[str, int]:
    """Delete long-removed jobs, texts no job uses, old runs and old changes, to stay inside
    500 MB."""
    old = now - timedelta(days=RUNS_KEEP_DAYS)
    statements = {
        "jobs": delete(Job).where(
            Job.removed_at < now - timedelta(days=settings.jobs_removed_keep_days)
        ),
        "texts": delete(JobText).where(
            # not a text whose jobs are being saved right now
            JobText.created_at < now - timedelta(days=1),
            ~exists().where(Job.text_hash == JobText.hash),
        ),
        "runs": delete(ScrapeRun).where(
            ScrapeRun.started_at < old, ScrapeRun.site_id.in_(select(JobSite.site_id))
        ),
        "changes": delete(JobChange).where(JobChange.created_at < old),
    }
    deleted: dict[str, int] = {}
    async with db.session() as s, s.begin():
        for name, statement in statements.items():
            done = await s.execute(statement.execution_options(synchronize_session=False))
            deleted[name] = int(getattr(done, "rowcount", 0) or 0)
    return deleted
