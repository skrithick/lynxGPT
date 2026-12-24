"""What the adapters of this package share: when a job's page is read, and what is kept of it."""

from __future__ import annotations

import asyncio
import html
import math
import re
from collections.abc import Awaitable
from collections.abc import Set as AbstractSet
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from jobs.listing import Record
from lynxlib.core.log import get_logger
from lynxlib.documents import parse_posted
from lynxlib.fetch import FetchError

log = get_logger("jobs.adapters")


@dataclass
class DetailBudget:
    """How long one read of a board may spend on job pages. The largest boards need hours: past
    `until` (event loop time) their other jobs come without a text, and the next run goes on."""

    until: float
    cut: bool = False  # set when jobs were left without their text
    oldest: datetime | None = None  # jobs posted before this are dropped later, so not opened
    refused: FetchError | None = None  # set once no more job pages are asked for
    failed: int = 0  # job pages in a row
    waiting: set[asyncio.Timeout] = field(default_factory=set)

    def failure(self, exc: FetchError) -> None:
        """Counts one, whatever its status: sites refuse with a 403, a 405 or a page of HTML.
        At `REFUSED_AFTER` no more pages are asked for, those waiting for their turn included."""
        self.failed += 1
        if self.failed < REFUSED_AFTER or self.refused:
            return
        self.refused = exc
        log.warning("adapter.details_refused", "Left the other job pages", error=str(exc))
        self.until = asyncio.get_running_loop().time()
        for limit in self.waiting:
            if not limit.expired():
                limit.reschedule(self.until)


detail_budget: ContextVar[DetailBudget | None] = ContextVar("detail_budget", default=None)

REFUSED_AFTER = 5  # job pages failing in a row before the rest are left for the next run
GONE = (404, 410)  # says something about one job, not about the site

LOCALE = re.compile(r"[a-z]{2}(-[A-Za-z]{2})?")


def needs_text(rec: Record, known: AbstractSet[str]) -> bool:
    """Whether to open a job's page: not for a known job, nor for one that is too old to keep.
    Some accounts still list thousands of postings from years ago."""
    if rec["ats_id"] in known:
        return False
    budget = detail_budget.get()
    if budget is None or budget.oldest is None:
        return True
    posted = parse_posted(rec.get("posted_date"), datetime.now(UTC))
    return posted is None or posted >= budget.oldest


async def detail[T](call: Awaitable[T]) -> T | None:
    """One job's page. None when it fails, the time for them is over or the site refuses them, so
    that the job is kept without its text and the next run asks again."""
    budget = detail_budget.get() or DetailBudget(math.inf)
    limit = asyncio.timeout_at(budget.until)
    try:
        async with limit:
            budget.waiting.add(limit)
            try:
                page = await call
            finally:
                budget.waiting.discard(limit)
    except TimeoutError:
        budget.cut = budget.cut or budget.refused is None
        return None
    except FetchError as exc:
        if not budget.refused:
            log.info("adapter.detail_failed", "Kept the job without its text", error=str(exc))
        if exc.status not in GONE:
            budget.failure(exc)
        return None
    budget.failed = 0
    return page


def with_facts(body: str | None, facts: dict[str, Any]) -> str:
    """The description with the board's structured facts listed under it; "" when there is none.

    They go into the text, not into record keys: a known job's detail is not read again, so a key
    that only the detail gives would be lost on the next run.
    """
    lines = [
        f"<li>{html.escape(name)}: {html.escape(value)}</li>"
        for name, value in facts.items()
        if isinstance(value, str) and value.strip()
    ]
    if not body:
        return ""
    if not lines:
        return body
    return f"{body}\n<h3>Job details</h3>\n<ul>{''.join(lines)}</ul>"
