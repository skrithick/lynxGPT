"""The long-running worker: scrapes boards as they come due, formats new texts, and has Claude
write the scrapers an admin asked for. Each works at its own pace, so none holds up another."""

from __future__ import annotations

import asyncio

from jobs.claude_queue import ask_and_collect
from jobs.formatter import format_pending
from jobs.labels import label_new
from jobs.operations import backlog
from jobs.pipeline import scrape
from jobs.settings import JobSettings
from jobs.store import prune
from jobs.trackers import run_digests
from lynxlib.core.errors import Conflict
from lynxlib.core.log import bind, get_logger
from lynxlib.core.repeat import repeat
from lynxlib.deps import Deps
from lynxlib.telemetry import measure

log = get_logger("jobs.worker")

SCRAPE_EVERY_S = 600.0
FORMAT_EVERY_S = 120.0
FORMAT_ROUND = 3000  # texts; new titles and places are read between rounds, some 20 minutes apart
CLAUDE_EVERY_S = 60.0
REST_S = 3600.0  # after a usage limit


async def work(deps: Deps, settings: JobSettings) -> None:
    """Run every step for ever, each beside the others."""

    # Without the model no text would ever stop waiting.
    limits = {} if deps.settings.llm_enabled else {"jobs_waiting_texts": 0}
    scraping = settings.model_copy(update=limits)

    async def scrape_due() -> bool:
        done = await scrape(deps.db, scraping, deps.clock, wait=True)
        if done.boards or done.held:  # a full database gets smaller only by this
            await prune(deps.db, settings, deps.clock.now())
            log.info("worker.scraped", "Scraped the due boards", **dict(done.boards))
        return False

    async def format_new() -> bool:
        parallel = settings.jobs_llm_parallel
        while True:
            if (await label_new(deps.db, deps.llm, deps.clock, parallel=parallel)).stopped_by:
                return True
            done = await format_pending(
                deps.db,
                deps.llm,
                settings,
                deps.clock,
                limit=FORMAT_ROUND,
                llm_settings=deps.settings,
            )
            if done.stopped_by or not (done.done and done.pending):
                return done.stopped_by is not None

    async def write_scrapers() -> bool:
        try:
            done = await ask_and_collect(deps.db, settings, deps.clock)
        except Conflict:  # `lynx jobs claude-run` is running
            return False
        return done.stopped_by is not None

    steps = [
        repeat("scrape", SCRAPE_EVERY_S, scrape_due, rest_s=REST_S),
        repeat("claude", CLAUDE_EVERY_S, write_scrapers, rest_s=REST_S),
    ]
    if deps.settings.llm_enabled:
        steps.append(repeat("format", FORMAT_EVERY_S, format_new, rest_s=REST_S))
    else:
        log.warning("worker.no_llm", "LLM_ENABLED is off: descriptions are not formatted")
    if deps.settings.logfire_token:
        gauges = {"jobs.backlog": lambda: backlog(deps.db)}
        steps.append(measure(gauges, deps.settings.telemetry_every_s))
    if deps.settings.email_enabled:
        steps.append(run_digests(deps, settings))
    with bind(app="jobs"):  # for monitoring
        await asyncio.gather(*steps)
