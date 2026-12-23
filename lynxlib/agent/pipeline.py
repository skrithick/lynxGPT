"""Crawl a site: preflight, recipe or exploration, a template or a written script, and accept it.

A site is claimed by its `running` row, so no database connection is held while a browser, a
script or the model works, and no other process crawls it. A script is accepted in one
transaction, only while that row is still `running` and the site is still to be scraped at the
address that was crawled. A row left by a process that died is closed by a later crawl, once it
is older than `crawl_timeout_s` lets any crawl be, so all processes need the same timeout.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from typing import Any

from sqlalchemy import Update, func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from lynxlib.agent.explore import explore
from lynxlib.agent.findings import Findings, PaginationFindings
from lynxlib.agent.generate import Failed, Report, validate, write_script
from lynxlib.agent.models import CrawlRun
from lynxlib.agent.pagination import check_pagination
from lynxlib.agent.platforms import known_platform
from lynxlib.agent.render import render
from lynxlib.agent.session import BrowserSession, preflight
from lynxlib.agent.settings import CrawlerSettings
from lynxlib.agent.task import ScrapeTask
from lynxlib.core.clock import Clock
from lynxlib.core.errors import ConfigError, LLMBudgetError, LLMCallError, LLMDisabledError
from lynxlib.core.log import bind, get_logger, scrub
from lynxlib.db import Database
from lynxlib.documents.text import storable
from lynxlib.llm import LLMClient
from lynxlib.records.embed import embed_records
from lynxlib.records.record import RecordType, RecordTypeError, lock_table
from lynxlib.records.sync import SyncResult, sync
from lynxlib.registry.models import Site
from lynxlib.review.service import mark_needs_review, open_review, resolve_review
from lynxlib.scripts.executor import run_script
from lynxlib.scripts.models import ScrapeRun, ScraperVersion
from lynxlib.scripts.runtime import STALE_MARGIN_S, error_text, result_values, to_the_end

log = get_logger("crawler")

# What preflight and the exploration report as themselves; any other block is "blocked".
OWN_REASONS = frozenset({"unreachable", "login_required", "captcha", "pdf_only"})
LLM_ERRORS = (LLMCallError, LLMDisabledError)
# So many crawls of a pending site failing so, one after another, send it to a person.
FAILURES_BEFORE_REVIEW = 3
RECURRING = frozenset({"error", "llm_unavailable"})
# Faults of this server or of the app, which say nothing about the site.
NOT_THE_SITE = (ConfigError, RecordTypeError, SQLAlchemyError)


@dataclass(frozen=True)
class CrawlOutcome:
    slug: str
    status: str  # accepted | needs_review | failed | skipped
    reason: str | None = None
    version: int | None = None
    crawl_run_id: int | None = None


@dataclass
class _Stats:
    steps: int = 0
    attempts: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    findings: dict[str, Any] = dataclasses.field(default_factory=dict)

    def values(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass(frozen=True)
class _Claim:
    run_id: int
    site: Site


@dataclass(frozen=True)
class _Script:
    """One that proved to work, to be accepted."""

    findings: Findings
    version: int
    source: str
    origin: str
    report: Report
    records: list[dict[str, Any]]


@dataclass(frozen=True)
class _Stop:
    """Why there is no script. `site_at_fault` puts the site before a person."""

    reason: str
    error: str | None = None
    site_at_fault: bool = True


class _Refused(Exception):
    def __init__(self, reason: str, detail: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


def _storable(value: Any) -> Any:
    """`value` as JSON the database takes: its texts without NULs, surrogates or passwords."""
    if isinstance(value, str):
        return storable(scrub(value))
    if isinstance(value, dict):
        return {_storable(k): _storable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_storable(v) for v in value]
    return value


def _no_second_page(p: PaginationFindings, first_page_count: int | None) -> bool:
    """Nothing to compare page 2 with: one response, or a first page too short to have a next."""
    if not first_page_count:
        return False
    return p.kind == "none" or bool(p.page_size and first_page_count < p.page_size)


def _open_row(run_id: int) -> Update:
    """An update of the crawl's row, which matches nothing once the row is closed."""
    return update(CrawlRun).where(CrawlRun.id == run_id, CrawlRun.status == "running")


async def _lock_run(s: AsyncSession, run_id: int) -> None:
    """Lock the crawl's row until the transaction ends; refused when it is closed."""
    query = select(CrawlRun.status).where(CrawlRun.id == run_id)
    if await s.scalar(query.with_for_update(key_share=True)) != "running":
        raise _Refused("run_closed")


async def _lock_site(s: AsyncSession, claim: _Claim) -> Site:
    site = await s.scalar(select(Site).where(Site.id == claim.site.id).with_for_update())
    if site is None:
        raise _Refused("not_found")
    return site


def _check_still_wanted(site: Site, claim: _Claim) -> None:
    if site.status == "disabled":
        raise _Refused("site_disabled")
    if site.url != claim.site.url:
        raise _Refused("url_changed")


class Crawler:
    """Writes the scripts for one kind of record. Embedding costs model tokens, so it happens
    only with `embed`."""

    def __init__(
        self,
        db: Database,
        llm: LLMClient,
        clock: Clock,
        kind: RecordType,
        task: ScrapeTask,
        settings: CrawlerSettings,
        *,
        explore: Callable[..., Awaitable[Any]] = explore,
        preflight: Callable[..., Awaitable[Any]] = preflight,
        executor: Callable[..., Awaitable[Any]] = run_script,
        embed: bool = False,
    ) -> None:
        self._settings = settings
        self._db = db
        self._llm = llm
        self._clock = clock
        self._kind = kind
        self._task = task
        self._explore = explore
        self._preflight = preflight
        self._executor = executor
        self._embed = embed

    async def crawl_pending(self, parallel: int = 1) -> list[CrawlOutcome]:
        """Crawl the pending sites, a few at a time. One that raises is reported as `failed`."""
        self._llm.ensure_ready()
        async with self._db.read() as s:
            query = select(Site.slug).where(Site.status == "pending").order_by(Site.slug)
            slugs = list((await s.execute(query)).scalars())
        slots = asyncio.Semaphore(max(1, min(parallel, self._settings.crawl_parallel)))

        async def one(slug: str) -> CrawlOutcome:
            async with slots:
                try:
                    return await self._crawl_site(slug, only_pending=True)
                except Exception as exc:
                    log.error("crawl.failed", "Crawl failed", exc_info=exc, site=slug)
                    return CrawlOutcome(slug, "failed", error_text(repr(exc)))

        return list(await asyncio.gather(*(one(slug) for slug in slugs)))

    async def crawl_site(self, slug: str) -> CrawlOutcome:
        return await self._crawl_site(slug)

    async def _crawl_site(self, slug: str, *, only_pending: bool = False) -> CrawlOutcome:
        self._llm.ensure_ready()
        stats = _Stats()
        claiming = asyncio.ensure_future(self._claim(slug, only_pending))
        try:
            claim = await to_the_end(claiming)
        except asyncio.CancelledError as exc:
            if not claiming.cancelled() and not claiming.exception():
                made = claiming.result()
                if isinstance(made, _Claim):
                    await self._abandon(made, stats, exc)
            raise
        if isinstance(claim, CrawlOutcome):
            log.info("crawl.not_started", f"Site not crawled: {claim.reason}", site=slug)
            return claim
        with bind(site=slug, crawl_run_id=claim.run_id):
            try:
                return await self._crawl(claim, stats)
            except BaseException as exc:
                await self._abandon(claim, stats, exc)
                raise

    async def _claim(self, slug: str, only_pending: bool) -> _Claim | CrawlOutcome:
        """Insert the site's `running` row, or say why the site is not to be crawled."""
        now = self._clock.now()
        oldest = now - timedelta(seconds=self._settings.crawl_timeout_s + STALE_MARGIN_S)
        async with self._db.session() as s, s.begin():
            # Held only for this short transaction: of two claims, one sees the other's row.
            lock = func.hashtext(f"lynxlib.agent.crawl:{slug}")
            await s.execute(select(func.pg_advisory_xact_lock(lock)))
            site_id = await s.scalar(select(Site.id).where(Site.slug == slug))
            if site_id is None:
                return CrawlOutcome(slug, "failed", "not_found")
            running = (CrawlRun.site_id == site_id) & (CrawlRun.status == "running")
            # Waits for a crawl that is writing its result, and then leaves its row alone.
            await s.execute(
                update(CrawlRun)
                .where(running, CrawlRun.started_at < oldest)
                .values(
                    status="failed",
                    reason_code="interrupted",
                    error="the process crawling it ended without closing the run",
                    finished_at=now,
                )
            )
            site = await s.scalar(select(Site).where(Site.id == site_id))
            if site is None:
                return CrawlOutcome(slug, "failed", "not_found")
            if site.status == "disabled" or (only_pending and site.status != "pending"):
                return CrawlOutcome(slug, "skipped", f"site_{site.status}")
            if await s.scalar(select(CrawlRun.id).where(running).limit(1)) is not None:
                return CrawlOutcome(slug, "skipped", "already_running")
            if site.status == "pending" and (error := await self._keeps_failing(s, site)):
                await mark_needs_review(s, site.id, "repeated_failures", error, now)
                return CrawlOutcome(slug, "needs_review", "repeated_failures")
            run = CrawlRun(
                site_id=site.id,
                status="running",
                browser_mode=site.browser_mode,
                started_at=now,
            )
            s.add(run)
            await s.flush()
            return _Claim(run.id, site)

    async def _keeps_failing(self, s: AsyncSession, site: Site) -> str | None:
        """The last error, when the latest crawls all got as far as the model and then failed.

        Only those since the site was last changed or sent to review, so that a person who puts it
        back gets new tries."""
        query = (
            select(CrawlRun)
            .where(CrawlRun.site_id == site.id, CrawlRun.started_at >= site.updated_at)
            .order_by(CrawlRun.started_at.desc(), CrawlRun.id.desc())
            .limit(FAILURES_BEFORE_REVIEW)
        )
        runs = list(await s.scalars(query))
        if len(runs) < FAILURES_BEFORE_REVIEW or not all(
            r.status == "failed" and r.reason_code in RECURRING and r.steps > 0 for r in runs
        ):
            return None
        return runs[0].error or runs[0].reason_code

    async def _abandon(self, claim: _Claim, stats: _Stats, exc: BaseException) -> None:
        """Close the row of a crawl that did not finish; the site stays as it was."""
        cancelled = isinstance(exc, asyncio.CancelledError)

        async def close() -> None:
            async with self._db.session() as s, s.begin():
                await s.execute(
                    _open_row(claim.run_id).values(
                        status="failed",
                        reason_code="cancelled" if cancelled else "error",
                        error="the crawl was cancelled" if cancelled else error_text(repr(exc)),
                        finished_at=self._clock.now(),
                        **stats.values(),
                    )
                )

        try:
            await to_the_end(asyncio.ensure_future(close()))
        except Exception as failure:  # the first error matters more; a later crawl closes the row
            log.error("crawl.not_closed", "Could not close the run", exc_info=failure)

    async def _crawl(self, claim: _Claim, stats: _Stats) -> CrawlOutcome:
        found: _Script | _Stop
        deadline = asyncio.timeout(self._settings.crawl_timeout_s)
        try:
            async with deadline:
                found = await self._find_script(claim, stats)
        except _Refused as refused:
            found = _Stop(refused.reason, site_at_fault=False)
        except LLMBudgetError as exc:  # the same site would cost as much again
            found = _Stop("budget_exhausted", str(exc))
        except LLM_ERRORS as exc:
            found = _Stop("llm_unavailable", str(exc), site_at_fault=False)
        except NOT_THE_SITE:
            raise
        except Exception as exc:
            if deadline.expired():
                found = _Stop("timeout", "the crawl took too long")
            else:
                log.error("crawl.crashed", "Crawl crashed", exc_info=exc)
                found = _Stop("agent_failed", repr(exc))
        # To the end also when cancelled: the row must say what was done to the site.
        if isinstance(found, _Stop):
            return await to_the_end(asyncio.ensure_future(self._give_up(claim, stats, found)))
        outcome, done = await to_the_end(asyncio.ensure_future(self._accept(claim, stats, found)))
        if self._embed and done:
            try:
                await embed_records(self._db, self._llm, self._kind, done.embed_ids)
            except Exception as exc:  # the records are saved; a backfill can embed them
                log.error("crawl.embed_failed", "Records were not embedded", exc_info=exc)
        return outcome

    async def _find_script(self, claim: _Claim, stats: _Stats) -> _Script | _Stop:
        site = claim.site
        pre, session = await self._preflight(
            site.url, self._task, self._settings, start_mode=site.browser_mode
        )
        if not pre.ok or session is None:
            if session is not None:
                await session.close()
            reason = pre.block_reason if pre.block_reason in OWN_REASONS else "blocked"
            return _Stop(reason, f"preflight: {pre.block_reason}")
        try:
            if pre.escalated:
                site.browser_mode = "headed"  # stored with the result
            f = await self._platform(session, site.url)
            if f is None:
                result = await self._explore(
                    session,
                    self._llm,
                    self._task,
                    self._settings,
                    url=site.url,
                    allowed_hosts=list(session.allowed_hosts),
                )
                f = result.findings
                self._want_text(f)
                stats.steps = result.steps
                stats.input_tokens = result.input_tokens
                stats.output_tokens = result.output_tokens
                stats.findings = _storable(f.model_dump())
                if result.stop_reason == "llm_unavailable":
                    return _Stop("llm_unavailable", result.error, site_at_fault=False)
                if result.stop_reason:
                    return _Stop(result.stop_reason, result.error)
                if not f.strategy or f.missing():
                    return _Stop("validation_failed", f"findings incomplete: {f.missing()}")
            else:
                stats.findings = _storable(f.model_dump())
        finally:
            await session.close()
        return await self._build(claim, stats, f)

    def _want_text(self, f: Findings) -> None:
        """The exploration records how to list; a task that keeps the text needs each page."""
        name = self._task.text_field
        listed = name in f.api.field_keys or name in f.html.field_selectors
        if name and not (listed or f.detail.api_url or f.detail.field_selectors):
            f.detail.page = True

    async def _platform(self, session: BrowserSession, url: str) -> Findings | None:
        """Findings of the task's recipe or a known platform once its pagination checks out.

        A shortcut only: any failure leaves the site to be explored.
        """
        before = list(session.allowed_hosts)
        try:
            page = await session.fetch(url)
            known = known_platform(url, page.text if page.status < 400 else None, self._task)
            if known is None:
                return None
            known.allowed_domains = list(dict.fromkeys([*known.allowed_domains, *before]))
            session.allowed_hosts.extend(h for h in known.allowed_domains if h not in before)
            check = await check_pagination(session, known)
            p = known.pagination
            p.verified = check.verified or _no_second_page(p, check.first_page_count)
            p.first_page_count, p.evidence = check.first_page_count, check.evidence
            known.sample = check.sample
            log.info("crawl.platform", "Known platform", verified=p.verified, evidence=p.evidence)
            if p.verified:
                return known
        except Exception as exc:
            log.info("crawl.platform_skipped", "Platform reader failed", error=repr(exc))
        session.allowed_hosts[:] = before  # the exploration starts as if this was not tried
        return None

    async def _build(self, claim: _Claim, stats: _Stats, f: Findings) -> _Script | _Stop:
        """The template's script if it works, else up to `crawl_max_attempts` written ones."""
        site = claim.site
        failed: Failed | None = None
        # -1 is the template; the others are the model's attempts.
        for attempt in (-1, *range(1, self._settings.crawl_max_attempts + 1)):
            version = await self._next_version(site.id)
            origin = "template" if attempt < 0 else "llm"
            if attempt < 0:
                source = render(f, self._task, slug=site.slug, version=version)
                if source is None:
                    log.info("crawl.no_template", "No template for these findings")
                    continue
            else:
                stats.attempts = attempt
                source = storable(
                    await write_script(
                        self._llm,
                        self._task,
                        f,
                        slug=site.slug,
                        version=version,
                        settings=self._settings,
                        failed=failed,
                    )
                )
            report, records = await validate(
                source,
                f,
                self._task,
                self._kind,
                site,
                llm=self._llm,
                settings=self._settings,
                now=self._clock.now(),
                executor=self._executor,
            )
            script = _Script(f, version, source, origin, report, records)
            if report.passed:
                return script
            log.info(
                "crawl.attempt_failed",
                f"Script rejected at {report.stage}",
                version=version,
                origin=origin,
                failures=report.failures,
            )
            await self._store_rejected(claim, script)
            if attempt > 0:
                failed = Failed(source, report)
        return _Stop("validation_failed", failed.report.text() if failed else None)

    async def _next_version(self, site_id: int) -> int:
        async with self._db.read() as s:
            query = select(func.max(ScraperVersion.version))
            latest = await s.scalar(query.where(ScraperVersion.site_id == site_id))
            return (latest or 0) + 1

    def _version(self, site_id: int, script: _Script, status: str) -> ScraperVersion:
        return ScraperVersion(
            site_id=site_id,
            version=script.version,
            status=status,
            strategy=script.findings.strategy or "html",
            origin=script.origin,
            allowed_domains=_storable(script.findings.allowed_domains),
            file_hash=hashlib.sha256(script.source.encode()).hexdigest(),
            source=script.source,
            validation_report=_storable(dataclasses.asdict(script.report)),
            created_at=self._clock.now(),
        )

    async def _store_rejected(self, claim: _Claim, script: _Script) -> None:
        async with self._db.session() as s, s.begin():
            await _lock_run(s, claim.run_id)
            await _lock_site(s, claim)
            s.add(self._version(claim.site.id, script, "rejected"))

    @asynccontextmanager
    async def _accepting(
        self,
        claim: _Claim,
        stats: _Stats,
        script: _Script,
        scrape_run_id: int,
        s: AsyncSession,
        done: SyncResult,
    ) -> AsyncIterator[None]:
        """Around the writes of the sync: the version, its run, the site and the review item
        change with the records or not at all. Locks in the order of the scheduled runs."""
        await _lock_run(s, claim.run_id)
        # Taken here, before the site's row, because the new run's row below refers to the site.
        await lock_table(s, self._kind.table)
        site = await _lock_site(s, claim)
        _check_still_wanted(site, claim)
        # As they were before this sync, which changes the count.
        was_active, last_count = site.status == "active", site.last_good_count
        await s.execute(
            update(ScraperVersion)
            .where(ScraperVersion.site_id == site.id, ScraperVersion.status == "accepted")
            .values(status="retired")
        )
        version = self._version(site.id, script, "accepted")
        s.add(version)
        await s.flush()
        # Before the sync writes: its change log refers to this row.
        run = ScrapeRun(
            id=scrape_run_id,
            site_id=site.id,
            scraper_version_id=version.id,
            trigger="crawl",
            status="running",
            started_at=self._clock.now(),
        )
        s.add(run)
        await s.flush()
        yield
        # A working script is not given up for one that finds far less.
        floor = (last_count or 0) * (1 - self._settings.scrape_drop_ratio)
        if was_active and done.valid < floor:
            raise _Refused("count_drop", f"{done.valid} records, {last_count} before")
        now = self._clock.now()
        await s.execute(
            update(ScrapeRun)
            .where(ScrapeRun.id == scrape_run_id)
            .values(
                status="succeeded",
                records_total=len(script.records),
                records_valid=done.valid,
                records_invalid=done.invalid,
                finished_at=now,
                **result_values(done),
            )
        )
        # The new script's count, even where the sync keeps a higher one for a later run.
        await s.execute(
            update(Site)
            .where(Site.id == site.id)
            .values(
                status="active",
                browser_mode=claim.site.browser_mode,
                last_good_count=done.valid,
                updated_at=now,
            )
        )
        await resolve_review(
            s, now=now, by="crawler", site_id=site.id, note=f"scraper v{script.version} accepted"
        )
        await s.execute(
            _open_row(claim.run_id).values(
                status="succeeded",
                browser_mode=claim.site.browser_mode,
                scraper_version_id=version.id,
                finished_at=now,
                **stats.values(),
            )
        )

    async def _accept(
        self, claim: _Claim, stats: _Stats, script: _Script
    ) -> tuple[CrawlOutcome, SyncResult | None]:
        slug = claim.site.slug
        # Taken ahead, as the sync stamps its changes with it; a sequence never rolls back.
        sequence = func.pg_get_serial_sequence(ScrapeRun.__tablename__, "id")
        async with self._db.session() as s, s.begin():
            scrape_run_id = (await s.execute(select(func.nextval(sequence)))).scalar_one()
        try:
            done = await sync(
                self._db,
                self._kind,
                claim.site.id,
                script.records,
                now=self._clock.now(),
                settings=self._settings,
                run_id=scrape_run_id,
                within=partial(self._accepting, claim, stats, script, scrape_run_id),
            )
        except _Refused as refused:
            at_fault = refused.reason == "count_drop"
            stop = _Stop(refused.reason, refused.detail, site_at_fault=at_fault)
            return await self._give_up(claim, stats, stop), None
        log.info(
            "crawl.accepted",
            "Scraper accepted",
            version=script.version,
            origin=script.origin,
            records=len(script.records),
            added=done.added,
            removed=done.removed,
        )
        return CrawlOutcome(slug, "accepted", None, script.version, claim.run_id), done

    async def _give_up(self, claim: _Claim, stats: _Stats, stop: _Stop) -> CrawlOutcome:
        """Close the row of a crawl without a script, and put the site before a person if the
        fault is the site's and it is still the site that was crawled. An active site keeps its
        script and goes on being scraped; only a review item is opened."""
        now = self._clock.now()
        slug = claim.site.slug
        error = None if stop.error is None else error_text(stop.error)
        reason, at_fault = stop.reason, stop.site_at_fault
        try:
            async with self._db.session() as s, s.begin():
                await _lock_run(s, claim.run_id)
                if at_fault:
                    site = await _lock_site(s, claim)
                    try:
                        _check_still_wanted(site, claim)
                    except _Refused as refused:
                        reason, at_fault = refused.reason, False
                status = "needs_review" if at_fault else "failed"
                await s.execute(
                    _open_row(claim.run_id).values(
                        status=status,
                        reason_code=reason,
                        error=error,
                        browser_mode=claim.site.browser_mode,
                        finished_at=now,
                        **stats.values(),
                    )
                )
                if not at_fault:
                    pass
                elif site.status == "active":
                    await open_review(s, site.id, reason, error, now)
                else:
                    await s.execute(
                        update(Site)
                        .where(Site.id == site.id)
                        .values(browser_mode=claim.site.browser_mode)
                    )
                    await mark_needs_review(s, site.id, reason, error, now)
        except _Refused as refused:
            status, reason = "failed", refused.reason
        log.warning(f"crawl.{status}", f"Crawl stopped: {reason}", reason=reason, error=error)
        return CrawlOutcome(slug, status, reason, None, claim.run_id)
