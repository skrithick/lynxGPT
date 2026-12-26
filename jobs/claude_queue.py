"""Sites that no tier can read: an admin sends them to Claude once, and Claude writes a scraper.

Claude works elsewhere: it watches a private GitHub repository, where we file a request and it
opens a pull request. What it writes goes live only if the guard passes it, it runs and its jobs
look real, and, unless `JOBS_CLAUDE_AUTO_ACCEPT` is on, only once a person merged it. With it on,
each commit is tried on the real site and Claude is told how it did, until the script works. It then
runs without Claude. Only if it stops working does the site come back to the list.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from typing import Any

from sqlalchemy import Select, case, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from jobs.browser import BrowserPool
from jobs.claude import MAX_TRIES, TASK, WORKS, request_for
from jobs.executor import MAX_RESULT_BYTES, ScriptError, read_result, script_settings
from jobs.http import open_http
from jobs.models import JobSite
from jobs.pipeline import REASON_CHARS, Tools, clean_listing, problem_with, why
from jobs.registry import DISMISSED, load_boards
from jobs.settings import JobSettings
from jobs.store import NO_SCRIPT, BoardResult, BoardState, save_results
from lynxlib.agent.generate import as_data
from lynxlib.agent.handoff import HandoffError, Pull, ScriptRepo
from lynxlib.agent.oneshot import MAX_REPORT_CHARS, Tried, try_script
from lynxlib.core.clock import Clock
from lynxlib.core.log import get_logger
from lynxlib.db import Database
from lynxlib.fetch import AsyncFetcher
from lynxlib.listing.source import PageSource
from lynxlib.registry.models import Site
from lynxlib.review.models import ReviewItem
from lynxlib.review.service import open_reviews, resolve_reviews
from lynxlib.scripts.executor import ExecResult, run_source
from lynxlib.scripts.guard import read_meta
from lynxlib.scripts.versions import activate_version, add_version
from lynxlib.telemetry import tracked

log = get_logger("jobs.claude_queue")

# Requests without an answer. Each starts a session on the Claude account, whose plan has limits.
OPEN_AT_ONCE = 3
ANSWER_WITHIN = timedelta(hours=24)
WORK_WITHIN = timedelta(hours=6)  # once a script was tried: nobody corrects it any more
SECOND_TRY = " (second try)"

STATES = ("waiting", "approved", "failed", "done")
# The first and third are open review items; the others are what the admin and Claude decided.
_state = case(
    (ReviewItem.reason_code == NO_SCRIPT, "failed"),
    (ReviewItem.id.is_not(None), "waiting"),
    else_=JobSite.claude_state,
)


def _sites[*Ts](query: Select[*Ts]) -> Select[*Ts]:
    """`query` over our active sites, each with its open review item, if any."""
    return (
        query.select_from(JobSite)
        .join(Site, Site.id == JobSite.site_id)
        .outerjoin(
            ReviewItem, (ReviewItem.site_id == JobSite.site_id) & (ReviewItem.status == "open")
        )
        .where(Site.status == "active")
    )


@dataclass
class ClaudeSummary:
    asked: list[str] = field(default_factory=list)
    written: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)
    # "claude_unconfigured" or "handoff" (GitHub): the sites stay approved and are tried later.
    stopped_by: str | None = None


async def list_sites(db: Database, state: str, limit: int = 1000) -> dict[str, Any]:
    """The sites in one of `STATES`, and how many are in each."""
    query = _sites(
        select(
            Site.slug,
            Site.name.label("company"),
            Site.url,
            _state.label("state"),
            JobSite.note.label("reason"),
            JobSite.fail_streak,
            Site.last_run_at,
            case((ReviewItem.reason_code == NO_SCRIPT, ReviewItem.detail)).label("note"),
        )
    )
    page = query.where(_state == state).order_by(Site.name, Site.slug).limit(limit)
    async with db.read() as s:
        rows = (await s.execute(page)).mappings().all()
        by_state = _sites(select(_state, func.count())).group_by(_state)
        counts = {name: int(n) for name, n in await s.execute(by_state)}
    return {
        "items": [dict(r) for r in rows],
        "total": counts.get(state, 0),
        "counts": {name: counts.get(name, 0) for name in STATES},
    }


async def _decide(
    s: AsyncSession, slugs: Sequence[str] | None, clock: Clock, note: str
) -> list[int]:
    """Close the question about the named sites, or every waiting one, and return their ids."""
    query = _sites(select(JobSite.site_id)).with_for_update(of=JobSite)
    if slugs is None:
        query = query.where(_state == "waiting")
    else:
        query = query.where(_state.in_(("waiting", "failed")), Site.slug.in_(slugs))
    ids = list(await s.scalars(query))
    await resolve_reviews(s, ids, now=clock.now(), by="admin", note=note)
    return ids


async def approve(db: Database, slugs: Sequence[str] | None, clock: Clock) -> int:
    """Send the named sites, or with None every waiting one, to Claude."""
    async with db.session() as s, s.begin():
        ids = await _decide(s, slugs, clock, "sent to Claude")
        await s.execute(
            update(JobSite)
            .where(JobSite.site_id.in_(ids))
            .values(claude_state="approved", claude_issue=None)
        )
    return len(ids)


async def dismiss(db: Database, slugs: Sequence[str], clock: Clock) -> int:
    """Stop trying the named sites, for good."""
    async with db.session() as s, s.begin():
        ids = await _decide(s, slugs, clock, "dismissed")
        await s.execute(
            update(JobSite)
            .where(JobSite.site_id.in_(ids))
            .values(claude_state=None, note=DISMISSED)
        )
        await s.execute(
            update(Site).where(Site.id.in_(ids)).values(status="disabled", updated_at=clock.now())
        )
    return len(ids)


@dataclass(frozen=True)
class _Sent:
    """An approved site."""

    board: BoardState
    reason: str  # why no tier could read it
    issue: int | None  # None: Claude is still to be asked

    @property
    def script(self) -> str:
        return f"scrapers/{self.board.slug}.py"


async def _approved(db: Database) -> list[_Sent]:
    query = _sites(select(Site, JobSite.note, JobSite.claude_issue)).where(
        JobSite.claude_state == "approved"
    )
    async with db.read() as s:
        rows = (await s.execute(query.order_by(Site.id))).all()
        boards = {b.id: b for b in await load_boards(s, [row[0] for row in rows])}
    return [_Sent(boards[site.id], note or "", issue) for site, note, issue in rows]


@tracked("jobs.claude", quiet=True)
async def ask_and_collect(
    db: Database, settings: JobSettings, clock: Clock, *, http: AsyncFetcher | None = None
) -> ClaudeSummary:
    """Ask Claude for a scraper for each approved site, and take in what it has written by now.

    Raises `Conflict` if another process is at it. `http` is for tests.
    """
    summary = ClaudeSummary()
    if not await _approved(db):
        return summary
    token = settings.github_token.get_secret_value()
    if not (settings.jobs_claude_repo and token):
        summary.stopped_by = "claude_unconfigured"
        log.warning("claude.unconfigured", "JOBS_CLAUDE_REPO or GITHUB_TOKEN is not set")
        return summary
    # Without retries, as `ScriptRepo` asks.
    http = http or open_http(settings.model_copy(update={"jobs_http_retries": 0}))
    browser = BrowserPool(settings)
    tools = Tools(settings, http, browser, clock)
    try:
        async with db.exclusive("jobs.claude"):
            repo = ScriptRepo(http, settings.jobs_claude_repo, token)
            sites = await _approved(db)
            pulls = await repo.pulls() if any(site.issue for site in sites) else []
            unanswered = 0
            for site in sites:
                if site.issue is not None:
                    unanswered += await _collect(db, repo, site, site.issue, pulls, tools, summary)
            new = [site for site in sites if site.issue is None]
            for site in new[: max(0, OPEN_AT_ONCE - unanswered)]:
                await _ask(db, repo, site, tools)
                summary.asked.append(site.board.slug)
    except HandoffError as exc:
        summary.stopped_by = exc.code
        log.warning("claude.stopped", "GitHub is not available", reason=exc.message)
    finally:
        await browser.aclose()
        await http.aclose()
    return summary


async def _ask(
    db: Database, repo: ScriptRepo, site: _Sent, tools: Tools, failed: Tried | None = None
) -> None:
    board, reason = site.board, site.reason
    try:
        evidence = await tools.browser.evidence(board.url)
    except Exception as exc:  # Claude can still look at the site itself
        evidence = PageSource(url=board.url, html="")
        reason = f"{reason}; evidence: {why(exc)}"
    text = await asyncio.to_thread(
        partial(request_for, tested=tools.settings.jobs_claude_auto_accept),
        board.company,
        board.url,
        evidence,
        [reason],
        site.script,
        failed,
    )
    title = f"Scraper for {board.slug}{SECOND_TRY if failed else ''}"
    request = f"requests/{board.slug}-{tools.clock.now():%Y%m%d%H%M%S}.md"
    issue = await repo.ask(title, request, text, site.script)
    async with db.session() as s, s.begin():
        await _set_claude_state(s, board.id, "approved", issue)
    log.info("claude.asked", "Asked Claude for a scraper", board=board.slug, issue=issue)


async def _collect(
    db: Database,
    repo: ScriptRepo,
    site: _Sent,
    issue: int,
    pulls: list[Pull],
    tools: Tools,
    summary: ClaudeSummary,
) -> bool:
    """Take in the answer about a site, if there is one. True: Claude has not answered yet."""
    board, now = site.board, tools.clock.now()
    merged_only = not tools.settings.jobs_claude_auto_accept
    answer = await repo.answer(issue, pulls, site.script, merged_only=merged_only)
    if answer.state == "proposed":
        return False
    # One that is still open is corrected in place: Claude waits for a report on each commit.
    testing = answer.pull if answer.pull and not answer.pull.closed else None
    if answer.state == "waiting":
        if answer.asked_at is None or now - answer.asked_at < ANSWER_WITHIN:
            return True
        note = f"no answer to issue #{issue} in {ANSWER_WITHIN.total_seconds() / 3600:g} hours"
    elif answer.state == "refused":
        note = answer.note
    elif testing and testing.head in (reports := await repo.reports(issue)):
        if answer.asked_at is None or now - answer.asked_at < WORK_WITHIN:
            return True
        note = f"no script that works after {len(reports)} tries: see results/{issue}"
    else:
        tried = None
        try:
            tried = await _try(answer.source, board, tools)
            if tried.problem is None:
                await _save(db, board, tried, issue, now, tools)
        except Exception as exc:  # one site must not stop the others
            note = why(exc)
        else:
            if tried.problem is None:
                summary.written.append(board.slug)
                log.info("claude.written", "Claude wrote a scraper", board=board.slug)
                said = f"It works: {board.last_good_count} jobs. It runs from now on."
                if testing:
                    await repo.report(issue, testing, _report(tried))
                await repo.finish(issue, answer.pull, said, accept=True)
                return False
            note = tried.problem
            if testing:
                await repo.report(issue, testing, _report(tried))
                if len(await repo.reports(issue)) < MAX_TRIES:
                    return True
            elif not answer.title.endswith(SECOND_TRY):
                said = f"The script was run and is not good enough:\n\n{tried.report()}"
                await _ask(db, repo, site, tools, tried)
                await repo.finish(issue, answer.pull, said, accept=False)
                return True
    note = " ".join(note.split())[:REASON_CHARS]
    summary.failed[board.slug] = note
    log.warning("claude.failed", "No scraper for this site", board=board.slug, reason=note)
    async with db.session() as s, s.begin():
        await _set_claude_state(s, board.id, None)
        await open_reviews(s, [(board.id, NO_SCRIPT, note)], now)
    await repo.finish(issue, answer.pull, f"No scraper: {note}", accept=False)
    return False


def _report(tried: Tried) -> str:
    """How a script did, for Claude: what came out, how often each field is filled, and its log."""
    records = tried.result.records
    keys = [*TASK.title_keys, *TASK.url_keys, *(f.name for f in TASK.fields)]
    filled = ", ".join(f"{k} {sum(bool(r.get(k)) for r in records)}" for k in keys)
    log_tail = as_data(tried.result.stderr_tail, MAX_REPORT_CHARS)
    return (
        f"{WORKS if tried.problem is None else 'NOT YET'}\n\n"
        f"Records with each field, of {len(records)}: {filled}\n\n"
        f"What came out:\n{as_data(tried.report().removeprefix('None'), MAX_REPORT_CHARS)}\n\n"
        f"The end of its log:\n{log_tail}\n"
    )


async def _set_claude_state(
    s: AsyncSession, site_id: int, state: str | None, issue: int | None = None
) -> None:
    await s.execute(
        update(JobSite)
        .where(JobSite.site_id == site_id)
        .values(claude_state=state, claude_issue=issue)
    )


async def _try(source: str, board: BoardState, tools: Tools) -> Tried:
    def problem(result: ExecResult) -> str | None:
        try:
            listing = read_result(result)
        except ScriptError as exc:
            return f"{exc.kind}: {exc.message}"
        cleaned = clean_listing(listing, board, tools)
        if not cleaned.jobs:
            left_out = Counter(cleaned.rejected).most_common(3)
            return f"no job in India came out; records left out: {left_out}"
        if not any(job.body for job in cleaned.jobs):
            return f"none of the {len(cleaned.jobs)} jobs has a description"
        return problem_with(listing, cleaned, board, tools.settings)

    return await try_script(
        source,
        board.url,
        slug=board.slug,
        version=1,
        check=problem,
        settings=script_settings(tools.settings),
        run=partial(run_source, max_result_bytes=MAX_RESULT_BYTES),
    )


async def _save(
    db: Database, board: BoardState, tried: Tried, issue: int, started: datetime, tools: Tools
) -> None:
    listing = read_result(tried.result)
    cleaned = await asyncio.to_thread(clean_listing, listing, board, tools)
    board.script = tried.source
    board.fail_streak = 0
    board.last_good_count = len(cleaned.jobs)
    result = BoardResult(
        board=board,
        status="ok",
        method="script",
        started_at=started,
        finished_at=tools.clock.now(),
        jobs=cleaned.jobs,
        complete=listing.complete,
    )
    now, meta = tools.clock.now(), read_meta(tried.source)
    version = await add_version(
        db,
        board.slug,
        tried.source,
        strategy=meta["strategy"],
        origin="claude",
        allowed_domains=meta["allowed_domains"],
        report={"issue": issue, "jobs": len(cleaned.jobs)},
        now=now,
    )
    await activate_version(db, board.slug, version, by="claude", now=now)
    async with db.session() as s, s.begin():
        await _set_claude_state(s, board.id, "done")
    await save_results(db, [result], tools.settings, now)
