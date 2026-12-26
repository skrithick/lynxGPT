"""Scraping: each due board through the cheapest tier that can read it, many boards at a time.

Order for a board: its saved script, or its platform's API; else plain requests, then Playwright.
What worked is remembered. A site that no tier can read is put on the admin's list for Claude
(see `claude_queue`), and stays unread until then.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import text

from jobs.adapters import adapters
from jobs.adapters._board import DetailBudget, detail_budget
from jobs.browser import BrowserPool
from jobs.executor import run_script
from jobs.extract import FoundPlatform
from jobs.formatter import count_waiting
from jobs.generic import read_html
from jobs.http import Servers, open_http
from jobs.listing import Listing
from jobs.normalize import CleanJob, clean_record, is_clickbait
from jobs.registry import claim_boards
from jobs.settings import JobSettings
from jobs.store import BoardResult, BoardState, load_known, save_results
from lynxlib.core.clock import Clock
from lynxlib.core.errors import LynxError
from lynxlib.core.lanes import Lanes
from lynxlib.core.log import get_logger
from lynxlib.db import Database
from lynxlib.db.batch import BatchWriter
from lynxlib.fetch import AsyncFetcher, BlockedError
from lynxlib.records.record import InvalidRecord
from lynxlib.scripts.runtime import error_text
from lynxlib.telemetry import report_source, tracked

log = get_logger("jobs.pipeline")

CLAIM_SIZE = 300
NEW_BOARD_TEXTS = 50  # what a board read for the first time is expected to bring; 44 on average
LOOK_AGAIN_S = 10.0  # while there is no room for more boards
# Boards read at a time from one platform, and from one group of servers (`http.py`). Some 20 such
# groups have a slow pace each: more boards would only wait in line there, and keep other sites out.
LANE_SIZE = 24
CLUSTER_LANE_SIZE = 8
MIN_FOR_DROP = 10  # a small board may really lose most of its jobs in a day
BELIEVE_AFTER = 2  # the same fall seen again after this many failures is real
MAX_BROKEN = 0.5  # share of records without a title or link, above which the page was misread
# Mass-posting accounts use ad wording in 25-78% of titles, real employers in at most 3%.
MAX_CLICKBAIT = 0.15
MIN_FOR_CLICKBAIT = 20
# Not "not_a_job": a board may list nothing but "Join our talent community".
_BROKEN = {"no_title", "title_length", "bad_url"}
REASON_CHARS = 500


@dataclass
class Tools:
    """What the tiers share during a run."""

    settings: JobSettings
    http: AsyncFetcher
    browser: BrowserPool
    clock: Clock
    servers: Servers = field(default_factory=Servers)


@dataclass
class Cleaned:
    jobs: list[CleanJob]
    rejected: Counter[str]


@dataclass
class RunSummary:
    boards: Counter[str] = field(default_factory=Counter)  # by run status
    methods: Counter[str] = field(default_factory=Counter)
    found: int = 0
    added: int = 0
    updated: int = 0
    removed: int = 0
    lost: list[str] = field(default_factory=list)
    held: str | None = None  # why boards were left for later: "waiting_texts" or "database_size"

    def count(self, r: BoardResult) -> None:
        self.boards[r.status] += 1
        if r.method:
            self.methods[r.method] += 1
        self.found += len(r.jobs)
        self.added += r.added
        self.updated += r.updated
        self.removed += r.removed


def clean_listing(listing: Listing, board: BoardState, tools: Tools) -> Cleaned:
    now, days = tools.clock.now(), tools.settings.jobs_max_age_days
    jobs: dict[str, CleanJob] = {}
    rejected: Counter[str] = Counter()
    for raw in listing.records:
        try:
            job = clean_record(
                raw, board_key=board.slug, company=board.company, now=now, max_age_days=days
            )
        except InvalidRecord as exc:
            rejected[exc.reason] += 1
        else:
            jobs[job.id] = job
    return Cleaned(list(jobs.values()), rejected)


def problem_with(
    listing: Listing, cleaned: Cleaned, board: BoardState, settings: JobSettings
) -> str | None:
    """Why a listing can't be trusted, or None. A wrong one would remove real jobs."""
    broken = sum(cleaned.rejected[r] for r in _BROKEN)
    if broken > MAX_BROKEN * len(listing.records):
        return f"{broken} of {len(listing.records)} records are not jobs"
    bait = sum(is_clickbait(j.title) for j in cleaned.jobs)
    if len(cleaned.jobs) >= MIN_FOR_CLICKBAIT and bait > MAX_CLICKBAIT * len(cleaned.jobs):
        return f"clickbait titles ({bait} of {len(cleaned.jobs)})"
    before = board.last_good_count or 0
    fell = len(cleaned.jobs) < before * (1 - settings.jobs_drop_ratio)
    if fell and before >= MIN_FOR_DROP and board.fail_streak < BELIEVE_AFTER:
        return f"only {len(cleaned.jobs)} jobs, {before} before"
    return None


def why(exc: BaseException) -> str:
    if isinstance(exc, TimeoutError):
        return "timed out"
    text = str(exc) if isinstance(exc, LynxError) else f"{type(exc).__name__}: {exc}"
    return " ".join(error_text(text).split())[:REASON_CHARS]


async def read_board(board: BoardState, known: set[str], tools: Tools) -> BoardResult:
    """Read one board with the first tier that gives a listing that can be trusted."""
    started = tools.clock.now()
    failures: list[str] = []
    blocked = False
    budget = DetailBudget(
        asyncio.get_running_loop().time(),
        oldest=started - timedelta(days=tools.settings.jobs_max_age_days),
    )
    detail_budget.set(budget)
    for method, read in _tiers(board, known, tools):
        # A site without a platform may turn out to have one on the way.
        for name, attempt in ((method, read), ("api", lambda: _read_api(board, known, tools))):
            try:
                listing = await attempt()
                cleaned = await asyncio.to_thread(clean_listing, listing, board, tools)
            except FoundPlatform as found:
                board.platform, board.config = found.platform, found.config
                continue
            except (
                Exception
            ) as exc:  # a page can break any parser; the other tiers and boards go on
                blocked = blocked or isinstance(exc, BlockedError)
                failures.append(f"{name}: {why(exc)}")
                if name == "api" and method != "api":  # the platform was a wrong lead
                    board.platform, board.config = None, {}
                break
            if problem := problem_with(listing, cleaned, board, tools.settings):
                failures.append(f"{name}: {problem}")
                break
            if budget.refused:
                failures.append(f"{name}: job pages refused: {why(budget.refused)}")
            board.fail_streak = 0
            board.last_good_count = len(cleaned.jobs)
            return BoardResult(
                board=board,
                status="ok",
                method=name,
                reason="; ".join(failures) or None,
                started_at=started,
                finished_at=tools.clock.now(),
                jobs=cleaned.jobs,
                # A refused page may have been the only one to say that its job is in India.
                complete=listing.complete and not budget.refused,
                more_texts=budget.cut,
            )
    board.fail_streak += 1
    # Claude can't help with a site that turns visitors away, or with a platform's own failure.
    needs_claude = not blocked and board.platform is None
    return BoardResult(
        board=board,
        status="blocked" if blocked else "forfeited" if needs_claude else "failed",
        reason="; ".join(failures)[: REASON_CHARS * 2],
        needs_claude=needs_claude,
        started_at=started,
        finished_at=tools.clock.now(),
    )


Tier = tuple[str, Callable[[], Awaitable[Listing]]]


def _tiers(board: BoardState, known: set[str], tools: Tools) -> list[Tier]:
    limit = tools.settings.jobs_board_timeout_s

    async def script() -> Listing:
        assert board.script is not None
        return await run_script(board.script, board.url, tools.settings, known=known)

    async def html() -> Listing:
        async with asyncio.timeout(limit):
            return await read_html(board.url, tools.http, known)

    async def browser() -> Listing:
        # The pool has its own time limits: waiting for a free page must not count as slowness.
        return await tools.browser.read(board.url, tools.http, known)

    if board.platform:
        return [("api", lambda: _read_api(board, known, tools))]
    generic: list[Tier] = [("html", html), ("browser", browser)]
    if board.method == "browser":
        generic.reverse()
    return [("script", script), *generic] if board.script else generic


async def _read_api(board: BoardState, known: set[str], tools: Tools) -> Listing:
    assert board.platform is not None
    budget = detail_budget.get()
    tools.servers.note(board.platform, board.config, board.url)
    async with asyncio.timeout(tools.settings.jobs_board_timeout_s) as limit:
        if budget:
            budget.seconds, budget.board = tools.settings.jobs_details_timeout_s, limit
        return await adapters()[board.platform].fetch(board.config, tools.http, known)


async def why_held(
    db: Database, settings: JobSettings, expected: int = 0
) -> tuple[str | None, int]:
    """Why no new board may be read now, if so, and for how many texts there is room."""
    most, max_mb = settings.jobs_waiting_texts, settings.jobs_database_max_mb
    if max_mb:
        async with db.read() as s:
            size = await s.scalar(text("SELECT pg_database_size(current_database()) / 1048576"))
        if (size or 0) >= max_mb:
            return "database_size", 0
    room = most - expected - await count_waiting(db) if most else CLAIM_SIZE * NEW_BOARD_TEXTS
    return (None, room) if room > 0 else ("waiting_texts", 0)


@tracked("jobs.scrape", quiet=True)
async def scrape(
    db: Database,
    settings: JobSettings,
    clock: Clock,
    *,
    slugs: Sequence[str] = (),
    limit: int | None = None,
    on_saved: Callable[[BoardResult], None] | None = None,
    wait: bool = False,
) -> RunSummary:
    """Read every due board, or the named ones, and save the results as they come in.

    When too many texts wait for the model the run ends early (`held`), or with `wait` goes on once
    they are fewer. A database that is too large always ends it. Named boards are read regardless.
    """
    summary = RunSummary()
    before: dict[str, int | None] = {}  # how many jobs each board had, for monitoring
    new: set[str] = set()  # boards being read for the first time, whose texts are not counted yet

    def saved(r: BoardResult) -> None:
        summary.count(r)
        report_source(
            r.board.slug,
            ok=r.status == "ok",
            status=r.status,
            found=len(r.jobs),
            before=before.pop(r.board.slug, None),
            seconds=(r.finished_at - r.started_at).total_seconds(),
            problem=r.reason,
            method=r.method,
            platform=r.board.platform,
            added=r.added,
            updated=r.updated,
            removed=r.removed,
            complete=r.complete,
            fail_streak=r.board.fail_streak,
        )
        new.discard(r.board.slug)
        if on_saved:
            on_saved(r)

    servers = Servers()
    http, browser = open_http(settings, servers), BrowserPool(settings)
    tools = Tools(settings, http, browser, clock, servers)

    async def save(batch: Sequence[BoardResult]) -> None:
        await save_results(db, batch, settings, clock.now())

    async def read(item: tuple[BoardState, set[str]]) -> BoardResult:
        return await read_board(*item, tools)

    writer = BatchWriter(
        save, name=lambda r: r.board.slug, size=lambda r: len(r.jobs) + 1, on_saved=saved
    )
    lanes = Lanes(read, writer.add, parallel=settings.jobs_boards_parallel)

    async def fitting() -> int:
        """How many more boards to take; waits while there is no room for one."""
        held = None
        while True:
            unsaved = len(new.difference(writer.lost))
            why, room = await why_held(db, settings, unsaved * NEW_BOARD_TEXTS)
            if why is None:
                return min(CLAIM_SIZE, max(1, room // NEW_BOARD_TEXTS))
            if not unsaved and not (wait and why == "waiting_texts"):
                summary.held = why
                log.warning("scrape.held", "No more boards are read for now", reason=why)
                return 0
            if why != held:
                log.info("scrape.waiting", "Waits before reading more boards", reason=why)
            held = why
            await asyncio.sleep(LOOK_AGAIN_S)

    async def claim() -> None:
        left = limit
        while left is None or left > 0:
            await lanes.has_room()
            size = CLAIM_SIZE if slugs else await fitting()
            if not size:
                break
            now = clock.now()
            size = size if left is None else min(size, left)
            boards = await claim_boards(db, now, len(slugs) or size, slugs)
            if not boards:
                break
            known = await load_known(db, [b.id for b in boards], now, settings)
            new.update(b.slug for b in boards if b.last_good_count is None)
            before.update((b.slug, b.last_good_count) for b in boards)
            for board in boards:
                cluster = servers.note(board.platform, board.config, board.url)
                lanes.put(
                    cluster or board.platform or "own",
                    (board, known.get(board.id, set())),
                    workers=CLUSTER_LANE_SIZE if cluster else LANE_SIZE,
                )
            if slugs:
                break
            left = None if left is None else left - len(boards)

    saving = asyncio.create_task(writer.run())
    try:
        async with lanes:
            await claim()
            await lanes.join()
    finally:
        await writer.close()
        await saving  # what was read is saved, also when the run is stopped
        await browser.aclose()
        await http.aclose()
    summary.lost = writer.lost
    return summary
