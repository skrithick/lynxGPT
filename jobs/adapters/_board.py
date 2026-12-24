"""What the adapters of this package share: when a job's page is read, and what is kept of it."""

from __future__ import annotations

import asyncio
import html
import re
from collections.abc import Awaitable
from collections.abc import Set as AbstractSet
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from jobs.listing import Record
from lynxlib.core.log import get_logger
from lynxlib.documents import parse_posted
from lynxlib.fetch import BlockedError, FetchError

log = get_logger("jobs.adapters")


@dataclass
class DetailBudget:
    """How long one read of a board may spend on job pages. The largest boards need hours: past
    `until` (event loop time) their other jobs come without a text, and the next run goes on."""

    until: float
    cut: bool = False  # set when jobs were left without their text
    oldest: datetime | None = None  # jobs posted before this are dropped later, so not opened


detail_budget: ContextVar[DetailBudget | None] = ContextVar("detail_budget", default=None)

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
    """One job's page; None when only that page fails or the time for them is over, so the job
    is kept without its text."""
    budget = detail_budget.get()
    try:
        async with asyncio.timeout_at(budget.until if budget else None):
            return await call
    except TimeoutError:
        if budget is None:
            raise
        budget.cut = True
        return None
    except BlockedError:
        raise
    except FetchError as exc:
        log.warning("adapter.detail_failed", "kept the job without its text", error=str(exc))
        return None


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
