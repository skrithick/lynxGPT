"""The list of boards: `boards.csv` is edited by people, the tables are what runs."""

from __future__ import annotations

import csv
import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import Text, case, column, func, select, update
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession

from jobs.adapters import adapters, detect
from jobs.models import JOBS, JobSite
from jobs.store import BoardState
from lynxlib.core.errors import UsageError
from lynxlib.db import Database
from lynxlib.db.batch import given_rows
from lynxlib.records.batch import SiteRecords, sync_many
from lynxlib.records.settings import RecordSettings
from lynxlib.registry.batch import claim_sites
from lynxlib.registry.models import Site
from lynxlib.registry.service import SiteEntry, apply_entries, disable_missing
from lynxlib.scripts.models import ScraperVersion

FIELDS = ("slug", "company", "url", "platform", "config")
LEASE = timedelta(hours=3)  # a crashed run's boards are due again after this
GONE = "removed from boards.csv"
DISMISSED = "dismissed by an admin"
OURS = select(JobSite.site_id)


@dataclass
class BoardRow:
    slug: str
    company: str
    url: str
    platform: str | None = None
    config: dict[str, Any] = field(default_factory=dict)


def read_boards(path: Path) -> list[BoardRow]:
    """The boards in the file. A bad row stops the import: a typo must not disable a board."""
    rows: dict[str, BoardRow] = {}
    with path.open(encoding="utf-8-sig", newline="") as f:
        for n, raw in enumerate(csv.DictReader(f), start=2):
            slug, company, url = ((raw.get(k) or "").strip() for k in FIELDS[:3])
            platform = (raw.get("platform") or "").strip() or None
            try:
                config = json.loads(raw.get("config") or "{}")
            except ValueError:
                config = None
            if not (slug and company and url.startswith(("http://", "https://"))):
                raise UsageError(f"{path.name} line {n}: slug, company and url are required")
            if platform is not None and platform not in adapters():
                raise UsageError(f"{path.name} line {n}: unknown platform {platform!r}")
            if not isinstance(config, dict):
                raise UsageError(f"{path.name} line {n}: config is not a JSON object")
            if slug in rows:
                raise UsageError(f"{path.name} line {n}: {slug!r} is listed twice")
            if platform is None and (found := detect(url)):
                platform, config = found
            rows[slug] = BoardRow(slug, company, url, platform, config)
    return list(rows.values())


def write_boards(path: Path, rows: Iterable[BoardRow]) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        out = csv.writer(f, lineterminator="\n")
        out.writerow(FIELDS)
        for r in sorted(rows, key=lambda r: r.slug):
            config = json.dumps(r.config, ensure_ascii=False, sort_keys=True) if r.config else ""
            out.writerow([r.slug, r.company, r.url, r.platform or "", config])


async def sync_boards(
    db: Database,
    rows: Sequence[BoardRow],
    *,
    now: datetime | None = None,
    interval_hours: int = 24,
) -> None:
    """Make the tables match the file. A board that left the file is disabled, not deleted."""
    if not rows:
        raise UsageError("the boards file is empty")
    now = now or datetime.now(UTC)
    entries = [SiteEntry(name=r.company, url=r.url, key=r.slug) for r in rows]
    async with db.session() as s, s.begin():
        await apply_entries(
            s, entries, default_interval=interval_hours, now=now, new_status="active"
        )
        await _save_boards(s, rows)
        gone = await disable_missing(s, [r.slug for r in rows], among=OURS, now=now)
        await s.execute(update(JobSite).where(JobSite.site_id.in_(gone)).values(note=GONE))
        # nobody checks its jobs any more, so they leave the search
        await sync_many(
            s,
            JOBS,
            [SiteRecords(site_id, {}) for site_id in gone],
            now=now,
            settings=RecordSettings(scrape_misses_to_remove=1),
        )


async def _save_boards(s: AsyncSession, rows: Sequence[BoardRow]) -> None:
    listed = given_rows(
        [column("slug", Text), column("platform", Text), column("config", JSONB)],
        [vars(r) for r in rows],
    )
    # Back in the file, a board runs again; one that an admin dismissed never does, though a new
    # address made `apply_entries` switch it on.
    await s.execute(
        update(Site)
        .where(
            Site.slug == listed.c.slug,
            JobSite.site_id == Site.id,
            JobSite.note.in_((GONE, DISMISSED)),
        )
        .values(status=case((JobSite.note == GONE, "active"), else_="disabled"))
        .execution_options(synchronize_session=False)
    )
    source = select(Site.id, listed.c.platform, listed.c.config).join(
        listed, listed.c.slug == Site.slug
    )
    new = insert(JobSite).from_select(["site_id", "platform", "config"], source)
    named = new.excluded.platform.is_not(None)
    await s.execute(
        new.on_conflict_do_update(
            index_elements=[JobSite.site_id],
            set_={
                # a platform found on the page by an earlier run stays unless the file names one
                "platform": func.coalesce(new.excluded.platform, JobSite.platform),
                "config": case((named, new.excluded.config), else_=JobSite.config),
                "note": func.nullif(JobSite.note, GONE),
            },
        )
    )


async def claim_boards(
    db: Database, now: datetime, size: int, slugs: Sequence[str] = ()
) -> list[BoardState]:
    """Take the next due boards (or the named ones) for this run, biggest first."""
    async with db.session() as s, s.begin():
        sites = await claim_sites(s, now=now, lease=LEASE, size=size, among=OURS, slugs=slugs)
        return await load_boards(s, sites)


async def load_boards(s: AsyncSession, sites: Sequence[Site]) -> list[BoardState]:
    """What the pipeline needs of these sites, in their order."""
    query = (
        select(JobSite, ScraperVersion.source)
        .outerjoin(
            ScraperVersion,
            (ScraperVersion.site_id == JobSite.site_id) & (ScraperVersion.status == "accepted"),
        )
        .where(JobSite.site_id.in_([site.id for site in sites]))
    )
    found = {own.site_id: (own, source) for own, source in await s.execute(query)}
    return [
        BoardState(
            id=site.id,
            slug=site.slug,
            company=site.name,
            url=site.url,
            platform=own.platform,
            config=own.config,
            method=own.method,
            fail_streak=own.fail_streak,
            last_good_count=site.last_good_count,
            script=source,
        )
        for site in sites
        for own, source in [found[site.id]]
    ]
