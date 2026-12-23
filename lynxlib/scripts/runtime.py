"""Scheduled runs: run a site's accepted script, judge the result, retry once, void or sync.

A site is claimed by its `running` row, so no database connection is held while its script runs
and no other process starts it. Every row that is claimed is closed again; one left by a process
that died is closed by a later run, once no live run could be that old. That age is computed from
the closer's timeouts, so all processes need the same ones. A result is saved only while its row
is still `running`, its version still accepted and its site still active at the same URL.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

from sqlalchemy import Update, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from lynxlib.core.clock import Clock
from lynxlib.core.errors import ConfigError
from lynxlib.core.log import bind, get_logger, scrub
from lynxlib.db import Database
from lynxlib.documents.text import storable
from lynxlib.llm import LLMClient
from lynxlib.records.embed import embed_records
from lynxlib.records.record import RecordType, RecordTypeError, normalized
from lynxlib.records.settings import RecordSettings
from lynxlib.records.sync import SyncResult, sync
from lynxlib.registry.models import Site
from lynxlib.review.service import mark_needs_review
from lynxlib.scripts.executor import ExecResult, run_script
from lynxlib.scripts.guard import check_source
from lynxlib.scripts.models import ScrapeRun, ScraperVersion
from lynxlib.scripts.settings import ScriptSettings

log = get_logger("runtime")

Executor = Callable[..., Awaitable[ExecResult]]
ATTEMPTS = 2
# Past the script's own time limits, for starting and ending processes and for the sync.
STALE_MARGIN_S = 900
_ERROR_CHARS = 2000


@dataclass(frozen=True)
class Verdict:
    ok: bool
    reason: str | None
    valid: int
    invalid: int


@dataclass(frozen=True)
class RunOutcome:
    site_slug: str
    # `discarded`: the script ran, but its result came too late to be used.
    status: str  # succeeded | voided | discarded | skipped | failed
    reason: str | None = None
    run_id: int | None = None
    sync: SyncResult | None = None
    attempts: int = 0
    needs_review: bool = False


def _readable(raw: object, kind: RecordType, defaults: Mapping[str, str], now: datetime) -> bool:
    try:
        values = normalized(kind, raw, defaults, now)
        if kind.in_scope:
            kind.in_scope(values)  # what it leaves out is valid; a record it breaks on is not
    except RecordTypeError:
        raise
    except Exception:  # `sync` logs these, if the run is trusted
        return False
    return True


def judge(
    result: ExecResult,
    last_good_count: int | None,
    kind: RecordType,
    defaults: Mapping[str, str],
    settings: ScriptSettings,
    now: datetime,
) -> Verdict:
    """Decide whether a script run is trustworthy enough to sync. Records are read as `sync`
    reads them; a `RecordTypeError` says nothing about the site and is raised."""
    if result.error_kind:
        return Verdict(False, result.error_kind, 0, 0)
    valid = sum(_readable(raw, kind, defaults, now) for raw in result.records)
    total = len(result.records)
    invalid = total - valid
    reason = None
    if valid == 0:
        reason = "zero_records"
    elif last_good_count and valid < last_good_count * (1 - settings.scrape_drop_ratio):
        reason = "count_drop"
    elif invalid / total > settings.scrape_max_invalid_ratio:
        reason = "too_many_invalid"
    return Verdict(reason is None, reason, valid, invalid)


@dataclass(frozen=True)
class _Claim:
    run_id: int
    site: Site
    version: ScraperVersion
    source: str


def result_values(done: SyncResult) -> dict[str, int]:
    """What a run's row says a sync did to the records."""
    return {
        "added": done.added,
        "updated": done.updated,
        "removed": done.removed,
        "reactivated": done.reactivated,
    }


class _Refused(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def error_text(text: str) -> str:
    """An error as it is stored: without passwords, fit for the database, and not too long."""
    return storable(scrub(text))[:_ERROR_CHARS]


def _open_row(run_id: int) -> Update:
    """An update of the run's row, which matches nothing once the row is closed."""
    return update(ScrapeRun).where(ScrapeRun.id == run_id, ScrapeRun.status == "running")


async def _lock_if_running(s: AsyncSession, run_id: int) -> bool:
    """Lock the run's row, so that it is not closed as stale before this transaction ends."""
    query = select(ScrapeRun.status).where(ScrapeRun.id == run_id)
    return await s.scalar(query.with_for_update(key_share=True)) == "running"


async def _still_accepted(s: AsyncSession, claim: _Claim) -> bool:
    """Only true to the end of the transaction for a caller that has locked the site's row."""
    query = (
        select(ScraperVersion.id)
        .join(Site, Site.id == ScraperVersion.site_id)
        .where(
            ScraperVersion.id == claim.version.id,
            ScraperVersion.status == "accepted",
            Site.status == "active",
            Site.url == claim.site.url,
        )
    )
    return await s.scalar(query) is not None


async def _close_as_replaced(s: AsyncSession, run_id: int, now: datetime, counts: Any) -> None:
    await s.execute(
        _open_row(run_id).values(
            status="voided",
            reason_code="version_changed",
            error="the site or its script's version was voided, moved or replaced while it ran",
            finished_at=now,
            **counts,
        )
    )


def _record_settings(settings: object) -> RecordSettings:
    if not isinstance(settings, RecordSettings):
        raise ConfigError("the settings of scheduled runs must include RecordSettings")
    return settings


async def to_the_end[T](task: asyncio.Future[T]) -> T:
    """Wait for `task` even when cancelled, and only then let the cancellation go on."""
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait([task])
        if not task.cancelled() and (failure := task.exception()):
            log.error("scrape.lost_error", "Failed while being cancelled", exc_info=failure)
        raise


class ScrapeRuntime:
    """Runs the scripts of one kind of record. `settings` must hold the record settings too, as
    the app's settings do. Embedding costs model tokens, so it happens only with `embed`."""

    def __init__(
        self,
        db: Database,
        llm: LLMClient,
        clock: Clock,
        kind: RecordType,
        settings: ScriptSettings,
        *,
        executor: Executor = run_script,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        embed: bool = False,
    ) -> None:
        self._settings = settings
        self._record_settings = _record_settings(settings)
        self._db = db
        self._llm = llm
        self._clock = clock
        self._kind = kind
        self._executor = executor
        self._sleep = sleep
        self._embed = embed

    async def due_slugs(self) -> list[str]:
        now = self._clock.now()
        due = (Site.next_run_at.is_(None)) | (Site.next_run_at <= now)
        return await self._active_slugs(due)

    async def all_active_slugs(self) -> list[str]:
        return await self._active_slugs()

    async def _active_slugs(self, *where: Any) -> list[str]:
        query = select(Site.slug).where(Site.status == "active", *where).order_by(Site.slug)
        async with self._db.read() as s:
            return list((await s.execute(query)).scalars())

    async def run_many(self, slugs: list[str], *, trigger: str) -> list[RunOutcome]:
        """Run the sites, a few at a time. One that raises is reported as `failed`."""
        slots = asyncio.Semaphore(self._settings.scrape_parallel)

        async def one(slug: str) -> RunOutcome:
            async with slots:
                try:
                    return await self.run_site(slug, trigger=trigger)
                except Exception as exc:
                    log.error("scrape.run_failed", "Run failed", exc_info=exc, site=slug)
                    return RunOutcome(slug, "failed", error_text(repr(exc)))

        return list(await asyncio.gather(*(one(s) for s in dict.fromkeys(slugs))))

    async def run_site(self, slug: str, *, trigger: str = "manual") -> RunOutcome:
        claiming = asyncio.ensure_future(self._claim(slug, trigger))
        try:
            claim = await to_the_end(claiming)
        except asyncio.CancelledError:
            if not claiming.cancelled() and not claiming.exception():
                made = claiming.result()
                if isinstance(made, _Claim):
                    await self._abandon(made, asyncio.CancelledError())
            raise
        if isinstance(claim, str):
            log.info("scrape.skipped", f"Site skipped: {claim}", site=slug, reason=claim)
            return RunOutcome(slug, "skipped", claim)
        with bind(run_id=claim.run_id, site=slug):
            try:
                return await self._run(claim)
            except BaseException as exc:
                await self._abandon(claim, exc)
                raise

    async def _claim(self, slug: str, trigger: str) -> _Claim | str:
        """Insert the site's `running` row, or say why the site is not to be run."""
        now = self._clock.now()
        limits = self._settings
        allowed = ATTEMPTS * limits.scrape_timeout_s + limits.scrape_retry_delay_s
        async with self._db.session() as s, s.begin():
            # Held only for this short transaction: of two claims, one sees the other's row.
            lock = func.hashtext(f"lynxlib.scripts.run:{slug}")
            await s.execute(select(func.pg_advisory_xact_lock(lock)))
            site_id = await s.scalar(select(Site.id).where(Site.slug == slug))
            if site_id is None:
                return "not_found"
            running = (ScrapeRun.site_id == site_id) & (ScrapeRun.status == "running")
            # Waits for a run that is saving its result, and then leaves its row alone.
            await s.execute(
                update(ScrapeRun)
                .where(
                    running,
                    ScrapeRun.started_at < now - timedelta(seconds=allowed + STALE_MARGIN_S),
                )
                .values(
                    status="failed",
                    reason_code="interrupted",
                    error="the process running it ended without closing the run",
                    finished_at=now,
                )
            )
            # Read after that wait, which may have been for a sync that changed the site.
            site = await s.scalar(select(Site).where(Site.id == site_id))
            if site is None:
                return "not_found"
            if site.status != "active":
                return f"site_{site.status}"
            version = await s.scalar(
                select(ScraperVersion)
                .where(ScraperVersion.site_id == site.id, ScraperVersion.status == "accepted")
                .order_by(ScraperVersion.version.desc())
                .limit(1)
            )
            if version is None:
                return "no_scraper"
            if not version.source:
                return "script_missing"
            if await s.scalar(select(ScrapeRun.id).where(running).limit(1)) is not None:
                return "already_running"
            run = ScrapeRun(
                site_id=site.id,
                scraper_version_id=version.id,
                trigger=trigger,
                status="running",
                started_at=now,
            )
            s.add(run)
            await s.flush()
            return _Claim(run.id, site, version, version.source)

    async def _abandon(self, claim: _Claim, exc: BaseException) -> None:
        """Close the row of a run that did not finish. A failed one waits for its next turn; one
        that was cancelled, or that this server could not run, stays due."""
        cancelled = isinstance(exc, asyncio.CancelledError)
        stays_due = cancelled or isinstance(exc, ConfigError)

        async def close() -> None:
            now = self._clock.now()
            async with self._db.session() as s, s.begin():
                closed = await s.scalar(
                    _open_row(claim.run_id)
                    .values(
                        status="failed",
                        reason_code="cancelled" if cancelled else "error",
                        error="the run was cancelled" if cancelled else error_text(repr(exc)),
                        finished_at=now,
                    )
                    .returning(ScrapeRun.id)
                )
                if closed is not None and not stays_due:
                    nxt = now + timedelta(hours=claim.site.scrape_interval_hours)
                    await s.execute(
                        update(Site).where(Site.id == claim.site.id).values(next_run_at=nxt)
                    )

        try:
            await to_the_end(asyncio.ensure_future(close()))
        except Exception as failure:  # the first error matters more; a later run closes the row
            log.error("scrape.not_closed", "Could not close the run", exc_info=failure)

    async def _execute(self, claim: _Claim) -> ExecResult:
        """Run the stored script from a private folder that goes when it has run."""
        if violations := check_source(claim.source):
            return ExecResult([], "guard_violation", "; ".join(violations), 0, "")
        with tempfile.TemporaryDirectory(prefix="lynx-script-", ignore_cleanup_errors=True) as tmp:
            script = Path(tmp) / "script.py"
            script.write_text(claim.source, encoding="utf-8", newline="\n")
            try:
                return await self._executor(
                    script,
                    site_url=claim.site.url,
                    allowed_domains=list(claim.version.allowed_domains),
                    mode=claim.site.browser_mode,
                    settings=self._settings,
                )
            except ConfigError:  # the server's fault, not the site's
                raise
            except Exception as exc:
                log.error("scrape.executor_crashed", "Executor raised", exc_info=exc)
                return ExecResult([], "script_error", f"executor crashed: {exc!r}", 0, "")

    async def _run(self, claim: _Claim) -> RunOutcome:
        site, version = claim.site, claim.version
        digest = hashlib.sha256(claim.source.encode()).hexdigest()
        if version.file_hash and digest != version.file_hash:
            log.warning(
                "scrape.hash_changed",
                "The stored script differs from the accepted version's hash",
                expected=version.file_hash,
                actual=digest,
            )
        defaults = {"name": site.name, "slug": site.slug, "url": site.url}
        duration = attempts = 0
        while True:
            attempts += 1
            result = await self._execute(claim)
            duration += result.duration_ms
            now = self._clock.now()
            verdict = judge(result, site.last_good_count, self._kind, defaults, self._settings, now)
            if verdict.ok:
                break
            log.warning(
                "scrape.attempt_failed",
                f"Attempt {attempts} failed: {verdict.reason}",
                reason=verdict.reason,
                error=result.error,
                records=len(result.records),
                valid=verdict.valid,
                invalid=verdict.invalid,
                last_good_count=site.last_good_count,
                stderr_tail=result.stderr_tail[-300:],
            )
            if attempts == ATTEMPTS:
                break
            await self._sleep(self._settings.scrape_retry_delay_s)
        counts = {
            "records_total": len(result.records),
            "records_valid": verdict.valid,
            "records_invalid": verdict.invalid,
            "attempts": attempts,
            "duration_ms": duration,
        }
        if not verdict.ok:
            voiding = self._void(claim, verdict.reason or "unknown", result.error, counts)
            return await to_the_end(asyncio.ensure_future(voiding))
        # To the end also when cancelled: the row must say what was done to the records.
        saving = self._save(claim, result, counts)
        outcome = await to_the_end(asyncio.ensure_future(saving))
        if self._embed and outcome.sync:
            try:
                await embed_records(self._db, self._llm, self._kind, outcome.sync.embed_ids)
            except Exception as exc:  # the records are saved; a backfill can embed them
                log.error("scrape.embed_failed", "Records were not embedded", exc_info=exc)
        return outcome

    @asynccontextmanager
    async def _while_wanted(
        self, claim: _Claim, counts: dict[str, int], s: AsyncSession, done: SyncResult
    ) -> AsyncIterator[None]:
        """Around the writes of a sync: they are kept only if the run is still wanted, and its
        row says `succeeded` exactly when they are."""
        if not await _lock_if_running(s, claim.run_id):
            raise _Refused("run_closed")
        yield
        # The sync holds the site's row by now, which whoever changes a version locks first.
        if not await _still_accepted(s, claim):
            raise _Refused("version_changed")
        await s.execute(
            _open_row(claim.run_id).values(
                status="succeeded",
                **result_values(done),
                finished_at=self._clock.now(),
                **counts,
            )
        )

    async def _save(self, claim: _Claim, result: ExecResult, counts: dict[str, int]) -> RunOutcome:
        # `now` is read here, not when the run began: it stamps `first_seen_at`, and whoever
        # looks for new records allows only a short time between that stamp and the commit.
        try:
            done = await sync(
                self._db,
                self._kind,
                claim.site.id,
                result.records,
                now=self._clock.now(),
                settings=self._record_settings,
                run_id=claim.run_id,
                within=partial(self._while_wanted, claim, counts),
            )
        except _Refused as refused:
            return await self._discard(claim, refused.reason, counts)
        log.info(
            "scrape.succeeded",
            "Run succeeded",
            added=done.added,
            updated=done.updated,
            removed=done.removed,
            reactivated=done.reactivated,
            attempts=counts["attempts"],
            out_of_scope=done.out_of_scope,
        )
        return RunOutcome(
            claim.site.slug, "succeeded", None, claim.run_id, done, counts["attempts"]
        )

    async def _discard(self, claim: _Claim, reason: str, counts: dict[str, int]) -> RunOutcome:
        """Nothing of the run is used: close its row, unless that is done already."""
        if reason == "version_changed":
            async with self._db.session() as s, s.begin():
                if await _lock_if_running(s, claim.run_id):
                    await _close_as_replaced(s, claim.run_id, self._clock.now(), counts)
                else:
                    reason = "run_closed"
        return self._discarded(claim, reason, counts["attempts"])

    def _discarded(self, claim: _Claim, reason: str, attempts: int) -> RunOutcome:
        log.warning("scrape.discarded", f"Result discarded: {reason}", reason=reason)
        return RunOutcome(claim.site.slug, "discarded", reason, claim.run_id, None, attempts)

    async def _void(
        self, claim: _Claim, reason: str, error: str | None, counts: dict[str, int]
    ) -> RunOutcome:
        """Record a run that is not trusted. No record is written."""
        site = claim.site
        now = self._clock.now()
        error = None if error is None else error_text(error)
        threshold = self._settings.scrape_unreachable_streak
        review = True
        async with self._db.session() as s, s.begin():
            if not await _lock_if_running(s, claim.run_id):
                return self._discarded(claim, "run_closed", counts["attempts"])
            await s.execute(select(Site.id).where(Site.id == site.id).with_for_update())
            if not await _still_accepted(s, claim):
                await _close_as_replaced(s, claim.run_id, now, counts)
                return self._discarded(claim, "version_changed", counts["attempts"])
            await s.execute(
                _open_row(claim.run_id).values(
                    status="voided", reason_code=reason, error=error, finished_at=now, **counts
                )
            )
            nxt = now + timedelta(hours=site.scrape_interval_hours)
            await s.execute(update(Site).where(Site.id == site.id).values(next_run_at=nxt))
            if reason == "unreachable":
                streak = (
                    await s.execute(
                        update(Site)
                        .where(Site.id == site.id)
                        .values(unreachable_streak=Site.unreachable_streak + 1)
                        .returning(Site.unreachable_streak)
                    )
                ).scalar_one()
                review = streak >= threshold
                log.info(
                    "scrape.unreachable_streak",
                    "Unreachable streak updated",
                    streak=streak,
                    threshold=threshold,
                )
            if review:
                await mark_needs_review(s, site.id, reason, error or reason, now)
        log.warning(
            "scrape.voided",
            f"Run voided: {reason}; no record was written",
            reason=reason,
            needs_review=review,
            attempts=counts["attempts"],
        )
        return RunOutcome(
            site.slug, "voided", reason, claim.run_id, None, counts["attempts"], review
        )
