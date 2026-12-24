"""Review queue: at most one open item per site; reopening updates the open one."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from lynxlib.core.errors import NotFound
from lynxlib.core.log import get_logger
from lynxlib.db import Database
from lynxlib.registry.models import Site
from lynxlib.registry.service import find_site
from lynxlib.review.models import ReviewItem

log = get_logger("review")


async def open_review(
    s: AsyncSession, site_id: int, reason: str, detail: str | None, now: datetime
) -> int:
    """Open (or refresh) the site's single open review item; returns its id."""
    return (await open_reviews(s, [(site_id, reason, detail)], now))[site_id]


async def open_reviews(
    s: AsyncSession, items: Sequence[tuple[int, str, str | None]], now: datetime
) -> dict[int, int]:
    """`open_review` for many sites in one statement: (site id, reason, detail) of each, a site
    at most once; returns the item ids by site id."""
    if not items:
        return {}
    statement = insert(ReviewItem).values(
        [
            {
                "site_id": site_id,
                "status": "open",
                "reason_code": reason,
                "detail": detail,
                "opened_at": now,
                "updated_at": now,
            }
            for site_id, reason, detail in items
        ]
    )
    statement = statement.on_conflict_do_update(
        index_elements=[ReviewItem.site_id],
        index_where=text("status = 'open'"),
        set_={
            "reason_code": statement.excluded.reason_code,
            "detail": statement.excluded.detail,
            "updated_at": now,
            "occurrences": ReviewItem.occurrences + 1,
        },
    )
    rows = await s.execute(statement.returning(ReviewItem.site_id, ReviewItem.id))
    opened = {row.site_id: row.id for row in rows}
    for site_id, reason, _ in items:
        log.info(
            "review.opened",
            "Review item opened",
            site_id=site_id,
            reason=reason,
            item_id=opened[site_id],
        )
    return opened


async def mark_needs_review(
    s: AsyncSession, site_id: int, reason: str, detail: str | None, now: datetime
) -> int:
    """Move the site to needs_review and open its review item."""
    await s.execute(
        update(Site).where(Site.id == site_id).values(status="needs_review", updated_at=now)
    )
    return await open_review(s, site_id, reason, detail, now)


async def resolve_review(
    s: AsyncSession,
    *,
    now: datetime,
    by: str,
    item_id: int | None = None,
    site_id: int | None = None,
    note: str | None = None,
) -> list[int]:
    """Resolve open item(s) by id or by site. The site's status is left unchanged."""
    if item_id is None and site_id is None:
        raise ValueError("item_id or site_id is required")
    cond = ReviewItem.id == item_id if item_id is not None else ReviewItem.site_id == site_id
    rows = await s.execute(
        update(ReviewItem)
        .where(cond, ReviewItem.status == "open")
        .values(
            status="resolved", resolved_at=now, resolved_by=by, resolution_note=note, updated_at=now
        )
        .returning(ReviewItem.id)
    )
    ids = list(rows.scalars())
    if ids:
        log.info("review.resolved", "Review item resolved", item_ids=ids, by=by)
    return ids


async def resolve_reviews(
    s: AsyncSession, site_ids: Sequence[int], *, now: datetime, by: str, note: str | None = None
) -> list[int]:
    """`resolve_review` for many sites in one statement; returns the sites that had an open item."""
    rows = await s.scalars(
        update(ReviewItem)
        .where(ReviewItem.site_id.in_(site_ids), ReviewItem.status == "open")
        .values(
            status="resolved", resolved_at=now, resolved_by=by, resolution_note=note, updated_at=now
        )
        .returning(ReviewItem.site_id)
        .execution_options(synchronize_session=False)
    )
    resolved = list(rows)
    if resolved:
        log.info("review.resolved", "Review items resolved", site_ids=resolved, by=by)
    return resolved


@dataclass(frozen=True)
class OpenItem:
    id: int
    site: str
    reason: str
    detail: str | None
    occurrences: int
    opened_at: datetime
    updated_at: datetime


async def list_open_items(db: Database) -> list[OpenItem]:
    async with db.read() as s:
        rows = await s.execute(
            select(ReviewItem, Site.slug)
            .join(Site, Site.id == ReviewItem.site_id)
            .where(ReviewItem.status == "open")
            .order_by(ReviewItem.opened_at, ReviewItem.id)
        )
        return [
            OpenItem(i.id, slug, i.reason_code, i.detail, i.occurrences, i.opened_at, i.updated_at)
            for i, slug in rows
        ]


@dataclass(frozen=True)
class ResolvedItem:
    id: int
    site: str
    site_status: str
    note: str | None


async def resolve_item(
    db: Database, item_id: int, *, by: str, note: str | None, now: datetime
) -> ResolvedItem:
    """Resolve the item; the site stays in needs_review."""
    async with db.session() as s, s.begin():
        ids = await resolve_review(s, now=now, by=by, item_id=item_id, note=note)
        if not ids:
            raise NotFound(f"no open review item {item_id}")
        slug, status = (
            await s.execute(
                select(Site.slug, Site.status)
                .join(ReviewItem, ReviewItem.site_id == Site.id)
                .where(ReviewItem.id == item_id)
            )
        ).one()
    log.info("review.item_resolved", "Review item resolved", item_id=item_id, by=by, site=slug)
    return ResolvedItem(item_id, slug, status, note)


@dataclass(frozen=True)
class VoidedSite:
    site: str
    status: str
    item_id: int
    reason: str


async def void_site(
    db: Database, slug: str, *, by: str, now: datetime, reason: str = "manual"
) -> VoidedSite:
    """Send a site to needs_review; what was scraped from it is untouched."""
    async with db.session() as s, s.begin():
        site = await find_site(s, slug)
        item_id = await mark_needs_review(s, site.id, "manual_void", reason, now)
    log.info("review.site_voided", "Site voided manually", site=slug, by=by, reason=reason)
    return VoidedSite(slug, "needs_review", item_id, reason)
