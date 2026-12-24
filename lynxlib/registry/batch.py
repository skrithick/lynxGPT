"""Claiming sites for a run, and closing them after it, many at a time."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import ColumnClause, DateTime, Integer, Select, column, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from lynxlib.db.batch import given_rows
from lynxlib.registry.models import Site

_TS = DateTime(timezone=True)


async def claim_sites(
    s: AsyncSession,
    *,
    now: datetime,
    lease: timedelta,
    size: int,
    among: Select[int],
    slugs: Sequence[str] = (),
) -> list[Site]:
    """Take up to `size` due active sites for this run, those with the most records first.

    They are not due again until `lease` has passed, by when `finish_sites` should have said when
    they really are; so the sites of a run that died come back by themselves. Two runs at once
    never take the same site. With `slugs`, those sites are taken, due or not. `among` selects
    the ids of the app's own sites, as the table is shared by all apps.
    """
    due = or_(Site.next_run_at.is_(None), Site.next_run_at <= now)
    order = (Site.last_good_count.desc().nulls_last(), Site.id)
    wanted = (
        select(Site.id)
        .where(Site.status == "active", Site.slug.in_(slugs) if slugs else due, Site.id.in_(among))
        .order_by(*order)
        .limit(size)
        .with_for_update(skip_locked=True, of=Site)
        .cte("wanted")
    )
    claim = (
        update(Site)
        .where(Site.id == wanted.c.id)
        .values(next_run_at=now + lease)
        .returning(Site)
        .execution_options(synchronize_session=False, populate_existing=True)
    )
    sites = await s.scalars(claim)
    return sorted(
        sites,
        key=lambda site: (site.last_good_count is None, -(site.last_good_count or 0), site.id),
    )


@dataclass(frozen=True)
class SiteOutcome:
    site_id: int
    finished_at: datetime
    next_run_at: datetime
    last_good_count: int | None = None  # None: the run gave no count to trust, the old one stays


async def finish_sites(s: AsyncSession, outcomes: Sequence[SiteOutcome]) -> None:
    """Write when each site was run, when it is due again, and how many records it had."""
    if not outcomes:
        return
    columns: list[ColumnClause[Any]] = [
        column("site_id", Integer),
        column("finished_at", _TS),
        column("next_run_at", _TS),
        column("last_good_count", Integer),
    ]
    done = given_rows(columns, [asdict(o) for o in outcomes])
    await s.execute(
        update(Site)
        .where(Site.id == done.c.site_id)
        .values(
            last_run_at=done.c.finished_at,
            next_run_at=done.c.next_run_at,
            last_good_count=func.coalesce(done.c.last_good_count, Site.last_good_count),
            updated_at=done.c.finished_at,
        )
        .execution_options(synchronize_session=False)
    )
