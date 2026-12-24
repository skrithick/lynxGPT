"""The versions of a site's script: list them, make one the accepted one, reject one."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from lynxlib.core.errors import Conflict, NotFound
from lynxlib.core.log import get_logger
from lynxlib.db import Database
from lynxlib.registry.models import Site
from lynxlib.registry.service import find_site
from lynxlib.review.service import mark_needs_review
from lynxlib.scripts.models import ScraperVersion

log = get_logger("versions")


@dataclass(frozen=True)
class VersionRow:
    version: int
    status: str
    origin: str
    strategy: str
    created_at: datetime
    validation: str  # the report's plain values, on one line


@dataclass(frozen=True)
class VersionChange:
    site: str
    version: int
    status: str
    site_status: str


def _summary(report: dict[str, Any]) -> str:
    parts = [f"{k}={v}" for k, v in report.items() if isinstance(v, str | int | float | bool)]
    return ", ".join(parts)[:80]


async def list_versions(db: Database, slug: str) -> list[VersionRow]:
    """Newest first."""
    async with db.read() as s:
        site = await find_site(s, slug)
        rows = await s.scalars(
            select(ScraperVersion)
            .where(ScraperVersion.site_id == site.id)
            .order_by(ScraperVersion.version.desc())
        )
        return [
            VersionRow(
                v.version,
                v.status,
                v.origin,
                v.strategy,
                v.created_at,
                _summary(v.validation_report or {}),
            )
            for v in rows
        ]


async def add_version(
    db: Database,
    slug: str,
    source: str,
    *,
    strategy: str,
    origin: str,
    allowed_domains: Sequence[str],
    report: dict[str, Any],
    now: datetime,
) -> int:
    """Store a script as the site's next version, a candidate; returns its number.

    It runs only once `activate_version` accepts it. Check it before: nothing here does.
    """
    async with db.session() as s, s.begin():
        site = await find_site(s, slug)
        await s.refresh(site, with_for_update=True)  # of two at once, each gets its own number
        latest = await s.scalar(
            select(func.max(ScraperVersion.version)).where(ScraperVersion.site_id == site.id)
        )
        version = (latest or 0) + 1
        s.add(
            ScraperVersion(
                site_id=site.id,
                version=version,
                status="candidate",
                strategy=strategy,
                origin=origin,
                allowed_domains=list(allowed_domains),
                file_hash=hashlib.sha256(source.encode()).hexdigest(),
                source=source,
                validation_report=report,
                created_at=now,
            )
        )
    log.info("versions.added", "Version stored", site=slug, version=version, origin=origin)
    return version


async def _locked(s: AsyncSession, slug: str, version: int) -> tuple[Site, ScraperVersion]:
    """The site, locked so that changes to its versions take turns, and the version."""
    site = await find_site(s, slug)
    await s.refresh(site, with_for_update=True)
    target = await s.scalar(
        select(ScraperVersion).where(
            ScraperVersion.site_id == site.id, ScraperVersion.version == version
        )
    )
    if target is None:
        raise NotFound(f"{slug} has no version {version}")
    return site, target


async def activate_version(
    db: Database, slug: str, version: int, *, by: str, now: datetime
) -> VersionChange:
    """Make `version` the accepted one (others retire) and reactivate the site."""
    async with db.session() as s, s.begin():
        site, target = await _locked(s, slug, version)
        if not target.source:
            raise Conflict(f"{slug} v{version} has no stored script")
        await s.execute(
            update(ScraperVersion)
            .where(
                ScraperVersion.site_id == site.id,
                ScraperVersion.status == "accepted",
                ScraperVersion.id != target.id,
            )
            .values(status="retired")
        )
        target.status = "accepted"
        site.status = "active"
        site.unreachable_streak = 0
        site.last_good_count = None  # a site that really shrank must be able to recover
        site.updated_at = now
    log.info("versions.activated", "Version activated", site=slug, version=version, by=by)
    return VersionChange(slug, version, "accepted", "active")


async def void_version(
    db: Database, slug: str, version: int, *, by: str, now: datetime
) -> VersionChange:
    """Reject a version; voiding the accepted one sends the site to needs_review."""
    async with db.session() as s, s.begin():
        site, target = await _locked(s, slug, version)
        was_accepted = target.status == "accepted"
        site_status = "needs_review" if was_accepted else site.status
        target.status = "rejected"
        if was_accepted:
            await mark_needs_review(s, site.id, "version_voided", f"v{version} voided by {by}", now)
    log.info("versions.voided", "Version voided", site=slug, version=version, by=by)
    return VersionChange(slug, version, "rejected", site_status)
