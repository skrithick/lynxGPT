"""When the daily digest is due, and the long-running loop that sends it."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from lynxlib.alerts.digest import Alerts, send_digests, window_end_of
from lynxlib.alerts.mail import EmailDisabledError
from lynxlib.alerts.models import DigestLog, SavedSearch
from lynxlib.alerts.saved import ENROLLED
from lynxlib.alerts.settings import AlertSettings
from lynxlib.core.clock import Clock
from lynxlib.core.log import get_logger
from lynxlib.db import Database

log = get_logger("alerts")


def _slot(day: date, hour: int, tz: str) -> datetime:
    """UTC instant of local hour:00 on `day` (zoneinfo resolves DST gaps and folds)."""
    return datetime(day.year, day.month, day.day, hour, tzinfo=ZoneInfo(tz)).astimezone(UTC)


def next_run_at(now: datetime, last_run_date: date | None, hour: int, tz: str) -> datetime:
    today = now.astimezone(ZoneInfo(tz)).date()
    if last_run_date is not None and last_run_date >= today:
        today += timedelta(days=1)
    return _slot(today, hour, tz)


def should_run(now: datetime, last_run_local_date: date | None, hour: int, tz: str) -> bool:
    today = now.astimezone(ZoneInfo(tz)).date()
    return now >= _slot(today, hour, tz) and (
        last_run_local_date is None or last_run_local_date < today
    )


async def last_run_date(db: Database, tz: str) -> date | None:
    """Local date of the newest real (not dry) digest run, from the log."""
    async with db.read() as s:
        at = await s.scalar(
            select(func.max(DigestLog.created_at)).where(DigestLog.status != "dry_run")
        )
    return at.astimezone(ZoneInfo(tz)).date() if at else None


async def run_loop(
    alerts: Alerts,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    stop: Callable[[], bool] = lambda: False,
) -> None:
    """Send the digests once a day. A run that crashes is tried again at the next poll; a person
    whose mail failed, at the next day's run."""
    cfg = alerts.settings
    last = await last_run_date(alerts.db, cfg.digest_tz)
    skipped: date | None = None
    log.info("digest.start", "Notifier started", last_run=str(last))
    while not stop():
        now = alerts.clock.now()
        today = now.astimezone(ZoneInfo(cfg.digest_tz)).date()
        if should_run(now, last, cfg.digest_hour, cfg.digest_tz):
            try:
                r = await send_digests(alerts)
            except EmailDisabledError:
                if skipped != today:
                    skipped = today
                    log.info("digest.skipped", "Digest due but email is disabled", day=str(today))
            except Exception as exc:
                log.error("digest.error", "Digest run crashed", error=type(exc).__name__)
            else:
                last = today
                log.info(
                    "digest.ran",
                    "Digest run finished",
                    sent=r.sent,
                    empty=r.empty,
                    failed=r.failed,
                )
        await sleep(cfg.digest_poll_s)


async def notification_status(
    db: Database, clock: Clock, settings: AlertSettings, user_id: int
) -> dict[str, Any]:
    """What a person is told about their digests."""
    async with db.read() as s:
        enrolled = bool(
            await s.scalar(
                select(func.count())
                .select_from(SavedSearch)
                .where(SavedSearch.user_id == user_id, *ENROLLED)
            )
        )
        watermark = await s.scalar(select(window_end_of(user_id)))
        last = (
            await s.execute(
                select(DigestLog.status, DigestLog.record_count, DigestLog.created_at)
                .where(DigestLog.user_id == user_id)
                .order_by(DigestLog.created_at.desc(), DigestLog.id.desc())
                .limit(1)
            )
        ).first()
    upcoming = None
    if enrolled:
        now = clock.now()
        ran = await last_run_date(db, settings.digest_tz)
        upcoming = max(next_run_at(now, ran, settings.digest_hour, settings.digest_tz), now)
    return {
        "enrolled": enrolled,
        "watermark": watermark,
        "next_digest_at": upcoming,
        "last_digest": (
            {
                "status": last.status,
                "record_count": last.record_count,
                "created_at": last.created_at,
            }
            if last
            else None
        ),
        "email_enabled": settings.email_enabled,
    }
