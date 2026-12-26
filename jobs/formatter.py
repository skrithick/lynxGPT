"""Format every pending job text once: pack texts into batches, send them, store what passes."""

from __future__ import annotations

import asyncio
import json
from collections import deque
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field, replace
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from jobs.layout import SCHEMA, SYSTEM, Layout, Posting, build_messages, read_reply, split_blocks
from jobs.settings import JobSettings
from lynxlib.core.clock import Clock
from lynxlib.core.errors import (
    LLMAuthError,
    LLMBudgetError,
    LLMCallError,
    LLMDisabledError,
    LLMQuotaError,
)
from lynxlib.core.log import get_logger
from lynxlib.db import Database
from lynxlib.llm import LLMClient, LLMResponse, LLMSettings, Purpose
from lynxlib.llm.budget import estimate_text

log = get_logger("jobs.format")

WRITE_TRIES = 3
PAGE = 400  # texts read at once
MAX_BAD_CALLS = 6  # in a row, before the run stops: the provider or the model is at fault
CALLS_PER_SLOT = 5  # a call outlasts the gap to the next one of its key and model about this often

# Only texts of jobs still listed; newest postings first.
_WANTED = """
    FROM job_texts t JOIN jobs j ON j.text_hash = t.hash AND j.removed_at IS NULL
    WHERE t.state = 'pending' AND t.body <> ''
"""
_HASHES = text(f"""
    SELECT hash FROM (
        SELECT t.hash, coalesce(
            CAST(p.answer->>'date' AS date),
            CAST(j.first_seen_at AS date) - coalesce(CAST(p.answer->>'days' AS int), 0)
        ) AS posted
        {
    _WANTED.replace(
        "WHERE", "LEFT JOIN job_labels p ON p.kind = 'posted' AND p.raw = j.posted_text WHERE"
    )
}
    ) x GROUP BY hash ORDER BY max(posted) DESC, hash LIMIT :limit
""")
_COUNT = text(f"SELECT count(DISTINCT t.hash) {_WANTED}")
_PAGE = text(f"""
    SELECT DISTINCT ON (t.hash) t.hash, t.body, t.attempts, j.title, j.company, j.location,
        j.job_type, j.experience_level, j.salary_min, j.salary_max, j.salary_currency,
        j.salary_period
    {_WANTED} AND t.hash = ANY(CAST(:hashes AS text[]))
    ORDER BY t.hash, j.first_seen_at DESC, j.id
""")
_COLUMNS = {
    "hash": "text",
    "state": "text",
    "attempts": "smallint",
    "body": "text",
    "company": "text",
    "summary": "text",
    "skills": "text[]",
    "category": "text",
    "education": "text",
    "job_type": "text",
    "work_mode": "text",
    "experience_min": "numeric",
    "experience_max": "numeric",
    "salary_min": "numeric",
    "salary_max": "numeric",
    "salary_currency": "text",
    "salary_period": "text",
    "quality": "text",
    "degree": "text",
    "branches": "text[]",
    "benefits": "text[]",
    "shift": "text",
    "travel": "boolean",
    "relocation": "boolean",
    "cgpa_min": "numeric",
    "marks_min": "numeric",
    "grad_years": "smallint[]",
    "walk_in": "boolean",
    "women": "boolean",
    "closes_on": "date",
    "industry": "text",
    "key_duties": "text[]",
    "key_needs": "text[]",
    "fresher": "boolean",
}
_SET = ", ".join(f"{c} = r.{c}" for c in _COLUMNS if c not in ("hash", "body", "skills"))
# `updated_at` is what tells the search index to read a job again.
_WRITE = text(f"""
    WITH r AS (
        SELECT * FROM jsonb_to_recordset(CAST(:rows AS jsonb))
        AS x({", ".join(f"{name} {kind}" for name, kind in _COLUMNS.items())})
    ), written AS (
        UPDATE job_texts t
        SET {_SET}, body = coalesce(r.body, t.body), skills = coalesce(r.skills, t.skills),
            formatted_at = CASE WHEN r.state = 'done' THEN CAST(:now AS timestamptz) END
        FROM r WHERE t.hash = r.hash AND t.state = 'pending'
        RETURNING t.hash, t.state
    )
    UPDATE jobs j SET updated_at = CAST(:now AS timestamptz)
    FROM written w WHERE j.text_hash = w.hash AND w.state <> 'pending'
""")


def site_fields(row: Any) -> str:
    """What the site says of a job outside its text: "Full time; 3-5 years; INR 400000-600000 a
    year"."""
    amounts = [
        f"{n:f}".partition(".")[0] for n in (row.salary_min, row.salary_max) if n is not None
    ]
    pay = "-".join(dict.fromkeys(amounts))
    if pay:
        pay = f"{row.salary_currency or 'INR'} {pay}"
        pay += f" a {row.salary_period}" if row.salary_period else ""
    said = (row.job_type, row.experience_level, pay)
    return "; ".join(x for x in said if x).replace("_", " ")


@dataclass(slots=True)
class FormatResult:
    done: int = 0
    failed: int = 0
    pending: int = 0  # still waiting in the database, those past `limit` included
    calls: int = 0  # replies paid for
    input_tokens: int = 0
    output_tokens: int = 0
    stopped_by: str | None = None  # an error code such as "llm_quota"; None: it ran to the end


@dataclass(frozen=True, slots=True)
class _Item:
    hash: str
    posting: Posting
    tokens: int
    attempts: int
    max_batch: int  # the largest batch it may be in; falls when a batch goes wrong


@dataclass(slots=True)
class _Batch:
    items: list[_Item] = field(default_factory=list)
    tokens: int = 0

    def takes(self, item: _Item, max_tokens: int) -> bool:
        size = len(self.items) + 1
        return self.tokens + item.tokens <= max_tokens and all(
            size <= i.max_batch for i in (item, *self.items)
        )

    def add(self, item: _Item) -> None:
        self.items.append(item)
        self.tokens += item.tokens


def pack(items: Iterable[_Item], max_tokens: int) -> list[_Batch]:
    """Largest first into the first batch with room, which fills batches well.

    An item too large for any batch gets its own.
    """
    batches: list[_Batch] = []
    for item in sorted(items, key=lambda i: i.tokens, reverse=True):
        batch = next((b for b in batches if b.takes(item, max_tokens)), None)
        if batch is None:
            batches.append(batch := _Batch())
        batch.add(item)
    return batches


def slots(settings: JobSettings, llm: LLMSettings) -> int:
    """Calls at once, so that no key waits for work; the client queues them for their turns."""
    own = len(llm.llm_api_keys) * max(1, len(llm.llm_models))
    alt = len(llm.llm_alt_api_keys) * len(llm.llm_alt_models)
    return settings.jobs_llm_parallel or CALLS_PER_SLOT * max(1, own + alt)


class _Run:
    def __init__(
        self,
        db: Database,
        llm: LLMClient,
        settings: JobSettings,
        clock: Clock,
        llm_settings: LLMSettings,
    ) -> None:
        self.db = db
        self.llm = llm
        self.settings = settings
        self.chars_per_token = llm_settings.llm_chars_per_token
        prompt = estimate_text(SYSTEM + json.dumps(SCHEMA), self.chars_per_token)
        room = llm_settings.llm_budget_agent - 2 * prompt  # its own estimate counts a little more
        self.batch_tokens = max(1000, min(settings.jobs_llm_batch_tokens, room))
        self.parallel = slots(settings, llm_settings)
        self.clock = clock
        self.result = FormatResult()
        self.hashes: deque[str] = deque()
        self.ready: deque[_Batch] = deque()
        self.spare: list[_Item] = []  # of a batch that was not full; joins the next page
        self.again: list[_Item] = []
        self.bad_calls = 0

    async def run(self, limit: int | None) -> FormatResult:
        async with self.db.read() as s:
            self.hashes.extend((await s.scalars(_HASHES, {"limit": limit})).all())
        calls: dict[asyncio.Task[LLMResponse], _Batch] = {}
        try:
            while True:
                while self.result.stopped_by is None and len(calls) < self.parallel:
                    batch = await self._next_batch()
                    if batch is None:
                        break
                    calls[asyncio.create_task(self._send(batch))] = batch
                if not calls:
                    break
                finished, _ = await asyncio.wait(calls, return_when=asyncio.FIRST_COMPLETED)
                rows: list[dict[str, Any]] = []
                for call in finished:
                    rows += self._settle(calls.pop(call), call)
                await self._write(rows)  # at once: what was paid for outlives an interruption
        finally:
            for call in calls:
                call.cancel()
            await asyncio.gather(*calls, return_exceptions=True)
        self.result.pending = await count_waiting(self.db)
        log.info("jobs.formatted", "Formatting finished", **asdict(self.result))
        return self.result

    async def _next_batch(self) -> _Batch | None:
        max_tokens = self.batch_tokens
        while not self.ready and self.hashes:
            hashes = [self.hashes.popleft() for _ in range(min(PAGE, len(self.hashes)))]
            batches = pack([*self.spare, *await self._read(hashes)], max_tokens)
            self.spare = batches.pop().items if self.hashes and batches else []
            self.ready.extend(batches)
        if not self.ready and self.again:
            self.ready.extend(pack(self.again, max_tokens))
            self.again = []
        return self.ready.popleft() if self.ready else None

    async def _read(self, hashes: list[str]) -> list[_Item]:
        async with self.db.read() as s:
            rows = (await s.execute(_PAGE, {"hashes": hashes})).all()
        items: list[_Item] = []
        for row in rows:
            posting = Posting(
                row.title, row.company, row.location, split_blocks(row.body), site_fields(row)
            )
            tokens = estimate_text(posting.rendered, self.chars_per_token)
            size = 1 if posting.instructs else self.settings.jobs_llm_batch_jobs
            items.append(_Item(row.hash, posting, tokens, row.attempts, size))
        return items

    async def _send(self, batch: _Batch) -> LLMResponse:
        return await self.llm.generate(
            build_messages([i.posting for i in batch.items]),
            purpose=Purpose.AGENT,  # its budget holds a full batch; REVIEW's does not
            json_schema=SCHEMA,
            temperature=0,  # the same text should read the same
            max_output_tokens=self.settings.jobs_llm_max_output_tokens,
        )

    def _settle(self, batch: _Batch, call: asyncio.Task[LLMResponse]) -> list[dict[str, Any]]:
        """The rows to write for a finished call; what is left of its batch goes back in line."""
        size = len(batch.items)
        try:
            reply = call.result()
        except (LLMQuotaError, LLMAuthError, LLMDisabledError, LLMBudgetError) as exc:
            self.result.stopped_by = exc.code
            return []
        except LLMCallError as exc:
            log.warning("jobs.format_call_failed", "A batch failed", jobs=size, code=exc.code)
            self._bad_call(exc.code)
            # perhaps one text the provider refuses: halve until it is alone, then it counts
            return self._retry(batch.items, (size + 1) // 2, counts=size == 1)
        self.result.calls += 1
        self.result.input_tokens += reply.usage.input_tokens
        self.result.output_tokens += reply.usage.output_tokens
        found = read_reply(reply.text, [i.posting for i in batch.items])
        if found:
            self.bad_calls = 0
        rows = [self._row(batch.items[n], "done", layout) for n, layout in found.items()]
        self.result.done += len(rows)
        rest = [item for n, item in enumerate(batch.items) if n not in found]
        if not rest:
            return rows
        cut = reply.finish_reason == "length"
        if not found and not cut:
            self._bad_call("bad_reply")
        log.info("jobs.format_retry", "Some texts are tried again", jobs=len(rest), cut=cut)
        if cut and size > 1:
            return rows + self._retry(rest, (size + 1) // 2, counts=False)
        return rows + self._retry(rest, max(1, size // 4), counts=True)

    def _bad_call(self, code: str) -> None:
        self.bad_calls += 1
        if self.bad_calls >= MAX_BAD_CALLS:
            self.result.stopped_by = self.result.stopped_by or code

    def _retry(self, items: Sequence[_Item], size: int, *, counts: bool) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for old in items:
            item = replace(old, attempts=old.attempts + counts, max_batch=min(old.max_batch, size))
            if item.attempts >= self.settings.jobs_llm_max_attempts:
                self.result.failed += 1
                rows.append(self._row(item, "failed"))
                continue
            self.again.append(item)
            if counts:
                rows.append(self._row(item, "pending"))
        return rows

    def _row(self, item: _Item, state: str, layout: Layout | None = None) -> dict[str, Any]:
        found = asdict(layout) if layout else {}
        if layout:
            # The full text is most of what a posting takes, and the page shows it only when
            # there are no key points.
            found["body"] = "" if layout.key_duties or layout.key_needs else layout.body
        return {**found, "hash": item.hash, "state": state, "attempts": item.attempts}

    async def _write(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        values = {"rows": json.dumps(rows), "now": self.clock.now()}
        for tries_left in range(WRITE_TRIES - 1, -1, -1):
            try:
                async with self.db.session() as s, s.begin():
                    await s.execute(_WRITE, values)
                return
            except DBAPIError as exc:  # a dropped connection, or a deadlock with a scrape's write
                if not tries_left:
                    raise
                log.warning("jobs.format_write_retry", "Saving again", error=type(exc).__name__)
                await asyncio.sleep(1.0)


async def count_waiting(db: Database) -> int:
    """The texts of listed jobs that the model has not read yet."""
    async with db.read() as s:
        return await s.scalar(_COUNT) or 0


async def format_pending(
    db: Database,
    llm: LLMClient,
    settings: JobSettings,
    clock: Clock,
    *,
    limit: int | None = None,
    llm_settings: LLMSettings | None = None,
) -> FormatResult:
    """Format the texts waiting for it, newest postings first, `limit` of them at most.

    `llm_settings` are those `llm` was built with (`deps.settings`); left out, the environment's.
    Quota errors end the run cleanly (`stopped_by`); the next run goes on from there.
    """
    return await _Run(db, llm, settings, clock, llm_settings or LLMSettings()).run(limit)
