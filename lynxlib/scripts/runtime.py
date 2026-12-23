"""Scheduled runs: run a site's accepted script, judge the result, retry once, void or sync.

A site is claimed by its `running` row, so no database connection is held while its script runs
and no other process starts it. Every row that is claimed is closed again; one left by a process
that died is closed by a later run, once no live run could be that old.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import tempfile
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select, update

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
_ERROR_CHARS = 500


@dataclass(frozen=True)
class Verdict:
    ok: bool
    reason: str | None
    valid: int
    invalid: int


@dataclass(frozen=True)
class RunOutcome:
    site_slug: str
    status: str  # succeeded | voided | skipped | failed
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


def _short(text: str) -> str:
    return storable(scrub(text))[:_ERROR_CHARS]


def _record_settings(settings: object) -> RecordSettings:
    if not isinstance(settings, RecordSettings):
        raise ConfigError("the settings of scheduled runs must include RecordSettings")
    return settings


async def _to_the_end[T](task: asyncio.Future[T]) -> T:
    """Wait for `task` even when cancelled, and only then let the cancellation go on."""
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait([task])
        if not task.cancelled():
            task.exception()  # seen, if it failed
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
                    return RunOutcome(slug, "failed", _short(repr(exc)))

        return list(await asyncio.gather(*(one(s) for s in dict.fromkeys(slugs))))

    async def run_site(self, slug: str, *, trigger: str = "manual") -> RunOutcome:
        claiming = asyncio.ensure_future(self._claim(slug, trigger))
        try:
            claim = await _to_the_end(claiming)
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
            site = await s.scalar(select(Site).where(Site.slug == slug))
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
            running = (ScrapeRun.site_id == site.id) & (ScrapeRun.status == "running")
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
        """Close the row of a run that did not finish. A failed one waits for its next turn; a
        cancelled one stays due."""
        cancelled = isinstance(exc, asyncio.CancelledError)

        async def close() -> None:
            now = self._clock.now()
            async with self._db.session() as s, s.begin():
                closed = await s.scalar(
                    update(ScrapeRun)
                    .where(ScrapeRun.id == claim.run_id, ScrapeRun.status == "running")
                    .values(
                        status="failed",
                        reason_code="cancelled" if cancelled else "error",
                        error="the run was cancelled" if cancelled else _short(repr(exc)),
                        finished_at=now,
                    )
                    .returning(ScrapeRun.id)
                )
                if closed is not None and not cancelled:
                    nxt = now + timedelta(hours=claim.site.scrape_interval_hours)
                    await s.execute(
                        update(Site).where(Site.id == claim.site.id).values(next_run_at=nxt)
                    )

        try:
            await _to_the_end(asyncio.ensure_future(close()))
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
            return await _to_the_end(asyncio.ensure_future(voiding))
        # To the end also when cancelled: the row must say what was done to the records.
        saving = self._save(claim, result, counts)
        outcome = await _to_the_end(asyncio.ensure_future(saving))
        if self._embed and outcome.sync:
            try:
                await embed_records(self._db, self._llm, self._kind, outcome.sync.embed_ids)
            except Exception as exc:  # the records are saved; a backfill can embed them
                log.error("scrape.embed_failed", "Records were not embedded", exc_info=exc)
        return outcome

    async def _save(self, claim: _Claim, result: ExecResult, counts: dict[str, int]) -> RunOutcome:
        # `now` is read here, not when the run began: it stamps `first_seen_at`, and whoever
        # looks for new records allows only a short time between that stamp and the commit.
        done = await sync(
            self._db,
            self._kind,
            claim.site.id,
            result.records,
            now=self._clock.now(),
            settings=self._record_settings,
            run_id=claim.run_id,
        )
        changed = {
            "added": done.added,
            "updated": done.updated,
            "removed": done.removed,
            "reactivated": done.reactivated,
        }
        async with self._db.session() as s, s.begin():
            await s.execute(
                update(ScrapeRun)
                .where(ScrapeRun.id == claim.run_id)
                .values(status="succeeded", finished_at=self._clock.now(), **changed, **counts)
            )
        log.info(
            "scrape.succeeded",
            "Run succeeded",
            attempts=counts["attempts"],
            out_of_scope=done.out_of_scope,
            **changed,
        )
        return RunOutcome(
            claim.site.slug, "succeeded", None, claim.run_id, done, counts["attempts"]
        )

    async def _void(
        self, claim: _Claim, reason: str, error: str | None, counts: dict[str, int]
    ) -> RunOutcome:
        """Record a run that is not trusted. No record is written."""
        site = claim.site
        now = self._clock.now()
        error = None if error is None else storable(error)
        threshold = self._settings.scrape_unreachable_streak
        review = True
        async with self._db.session() as s, s.begin():
            await s.execute(
                update(ScrapeRun)
                .where(ScrapeRun.id == claim.run_id)
                .values(status="voided", reason_code=reason, error=error, finished_at=now, **counts)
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
                await mark_needs_review(s, site.id, reason, (error or reason)[:2000], now)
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
