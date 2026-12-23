"""Site registry: a user-edited YAML list synced into the `sites` table."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from lynxlib.core.errors import NotFound, UsageError
from lynxlib.core.log import get_logger
from lynxlib.db import Database
from lynxlib.registry.models import Site
from lynxlib.registry.settings import MAX_INTERVAL_H
from lynxlib.review.models import ReviewItem

log = get_logger("registry")


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


class SiteEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    url: str
    interval_hours: int | None = Field(default=None, ge=1, le=MAX_INTERVAL_H)

    @field_validator("url")
    @classmethod
    def _http_url(cls, v: str) -> str:
        parts = urlsplit(v.strip())
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("must be an absolute http(s) URL")
        return v.strip()

    # After `_http_url`, so that it sees a URL with its surrounding space already removed.
    @field_validator("name", "url")
    @classmethod
    def _printable(cls, v: str) -> str:
        if any(unicodedata.category(c) == "Cc" for c in v):
            raise ValueError("must not contain control characters")
        return v

    @property
    def slug(self) -> str:
        return slugify(self.name)


def _read_yaml(path: Path) -> Any:
    try:
        text = path.read_text(encoding="utf-8-sig")  # Windows editors may add a byte-order mark
    except (OSError, UnicodeDecodeError) as exc:
        raise UsageError(f"cannot read {path}: {exc}") from exc
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as exc:  # its message gives the line and column
        raise UsageError(f"{path} is not valid YAML: {exc}") from exc
    # A bad date, a bad tagged value or deep nesting raise built-in errors, some with no message.
    except Exception as exc:
        raise UsageError(f"{path} is not valid YAML: {exc!r}") from exc


def load_sites_file(path: Path) -> list[SiteEntry]:
    """Validate the whole file; raise one UsageError listing every problem."""
    data = _read_yaml(path)
    raw = data.get("sites") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        raise UsageError(f"{path} must contain a top-level 'sites:' list")
    problems: list[str] = []
    entries: list[SiteEntry] = []
    seen: dict[str, int] = {}
    for i, item in enumerate(raw):
        try:
            entry = SiteEntry.model_validate(item)
        except ValidationError as exc:
            for err in exc.errors():
                where = "".join(f".{part}" for part in err["loc"])
                problems.append(f"sites[{i}]{where}: {err['msg']}")
            continue
        if not entry.slug:
            problems.append(f"sites[{i}].name: produces an empty slug")
        elif entry.slug in seen:
            first = seen[entry.slug]
            problems.append(f"sites[{i}].name: slug '{entry.slug}' duplicates sites[{first}]")
        seen.setdefault(entry.slug, i)
        entries.append(entry)
    if problems:
        raise UsageError("sites file is invalid; nothing was changed:\n  " + "\n  ".join(problems))
    return entries


@dataclass(frozen=True)
class SyncRow:
    slug: str
    action: str  # "created", "updated" or "unchanged"
    changes: tuple[str, ...] = ()


async def sync_sites(
    db: Database, entries: list[SiteEntry], *, default_interval: int, now: datetime
) -> list[SyncRow]:
    """Insert new sites as pending; update known ones, re-crawling on a new URL. Never deletes."""
    rows: list[SyncRow] = []
    async with db.session() as s, s.begin():
        # One sync at a time, so that two do not both insert a site that is new to them.
        lock = func.hashtext("lynxlib.registry.sync")
        await s.execute(select(func.pg_advisory_xact_lock(lock)))
        known = select(Site).where(Site.slug.in_([e.slug for e in entries]))
        existing = {site.slug: site for site in (await s.execute(known)).scalars()}
        new_rows = []
        for e in entries:
            interval = e.interval_hours or default_interval
            site = existing.get(e.slug)
            if site is None:
                new_rows.append(
                    {
                        "slug": e.slug,
                        "name": e.name,
                        "url": e.url,
                        "status": "pending",
                        "scrape_interval_hours": interval,
                        "created_at": now,
                        "updated_at": now,
                    }
                )
                rows.append(SyncRow(e.slug, "created"))
                continue
            changes = []
            if site.name != e.name:
                changes.append(f"name: {site.name!r} -> {e.name!r}")
                site.name = e.name
            if site.scrape_interval_hours != interval:
                changes.append(f"interval: {site.scrape_interval_hours}h -> {interval}h")
                site.scrape_interval_hours = interval
            if site.url != e.url:
                changes.append(f"url: {site.url!r} -> {e.url!r} (needs a new crawl)")
                site.url = e.url
                site.status = "pending"
                site.last_good_count = None  # another page may hold far fewer
            if changes:
                site.updated_at = now
            rows.append(SyncRow(e.slug, "updated" if changes else "unchanged", tuple(changes)))
        if new_rows:
            await s.execute(insert(Site).values(new_rows))
    log.info(
        "registry.synced",
        "Site registry synced",
        created=sum(r.action == "created" for r in rows),
        updated=sum(r.action == "updated" for r in rows),
    )
    return rows


async def find_site(s: AsyncSession, slug: str) -> Site:
    site = (await s.execute(select(Site).where(Site.slug == slug))).scalar_one_or_none()
    if site is None:
        raise NotFound(f"no such site: {slug}")
    return site


@dataclass(frozen=True)
class SiteRow:
    slug: str
    name: str
    url: str
    status: str
    browser_mode: str
    scrape_interval_hours: int
    last_run_at: datetime | None
    next_run_at: datetime | None
    open_review: str | None  # the open item's reason


async def list_sites(db: Database) -> list[SiteRow]:
    open_review = (
        select(ReviewItem.reason_code)
        .where(ReviewItem.site_id == Site.id, ReviewItem.status == "open")
        .scalar_subquery()
        .label("open_review")
    )
    stmt = select(
        Site.slug,
        Site.name,
        Site.url,
        Site.status,
        Site.browser_mode,
        Site.scrape_interval_hours,
        Site.last_run_at,
        Site.next_run_at,
        open_review,
    ).order_by(Site.slug)
    async with db.read() as s:
        return [SiteRow(**r._mapping) for r in await s.execute(stmt)]
