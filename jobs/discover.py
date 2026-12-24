"""Find boards with jobs in India among lists of careers URLs, and add them to `boards.csv`."""

from __future__ import annotations

import asyncio
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from jobs.adapters import detect, probe
from jobs.registry import BoardRow
from jobs.settings import JobSettings
from lynxlib.core.log import get_logger
from lynxlib.documents import slugify
from lynxlib.fetch import AsyncFetcher, FetchError, host_of

log = get_logger("jobs.discover")

_WORD_BREAK = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|[-_+]|%20")
# Agencies and aggregators repost other employers' jobs, by the thousand on SmartRecruiters.
AGENCY = re.compile(
    r"\b(hr|staffing|manpower|placements?|recruit\w*|consult\w*|e ?services|outsourc\w*"
    r"|jobs for|jobgether|jobsforhumanity)\b",
    re.I,
)
AGENCY_MIN_JOBS = 50
PRIVATE = re.compile(r"non-?public|internal", re.I)  # links that don't open for the public
MAX_LINE = 2000


@dataclass
class Found:
    rows: list[BoardRow] = field(default_factory=list)
    skipped: Counter[str] = field(default_factory=Counter)
    unreadable: list[str] = field(default_factory=list)  # boards whose probe failed


def read_urls(paths: Iterable[Path]) -> list[str]:
    """Every URL in the text files (or the `.txt` files of a folder), one per line."""
    files = [f for p in paths for f in (sorted(p.glob("*.txt")) if p.is_dir() else [p])]
    urls: dict[str, None] = {}
    for f in files:
        for line in f.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            url = line.strip()
            if url.startswith(("http://", "https://")) and len(url) < MAX_LINE:
                urls[url] = None
    return list(urls)


def identity(platform: str, config: dict[str, Any]) -> tuple[str, ...]:
    """What makes two configs the same board, whatever filters they hold."""
    if "host" in config and "site" in config:
        return (platform, str(config["host"]).lower(), str(config["site"]).lower())
    key = next((str(v) for k, v in config.items() if k != "region" and isinstance(v, str)), "")
    return (platform, key.lower())


def display_name(platform: str, config: dict[str, Any], url: str) -> str:
    """A readable name from the board's id, until a posting names the employer."""
    raw = next(
        (str(config[k]) for k in ("company", "token", "org", "slug", "tenant") if config.get(k)),
        host_of(url).split(".")[0],
    )
    words = _WORD_BREAK.sub(" ", raw).split()
    return " ".join(w if any(c.isupper() for c in w) else w.capitalize() for w in words) or raw


def excluded(platform: str, name: str, jobs: int) -> str | None:
    if PRIVATE.search(name):
        return "private"
    if platform == "smartrecruiters" and jobs >= AGENCY_MIN_JOBS and AGENCY.search(name):
        return "agency"
    return None


async def discover(
    urls: Sequence[str], listed: Sequence[BoardRow], http: AsyncFetcher, settings: JobSettings
) -> Found:
    """Probe each board that is not listed yet; keep those with jobs in India."""
    found = Found()
    seen = {identity(r.platform, r.config) for r in listed if r.platform}
    slugs = {r.slug for r in listed}
    todo: list[tuple[str, str, dict[str, Any]]] = []
    for url in urls:
        match = detect(url)
        if match is None:
            found.skipped["not a known platform"] += 1
        elif (key := identity(*match)) in seen:
            found.skipped["already listed"] += 1
        else:
            seen.add(key)
            todo.append((url, *match))
    slots = asyncio.Semaphore(settings.jobs_http_concurrency)

    async def count(url: str, platform: str, config: dict[str, Any]) -> int | None:
        async with slots:
            try:
                return await probe(platform, config, http)
            except FetchError as exc:
                log.info("discover.unreadable", "Could not probe", url=url, error=exc.message)
            except Exception as exc:  # one odd board must not end a run over thousands
                log.warning("discover.error", "Could not probe", url=url, error=repr(exc))
            found.unreadable.append(url)
            return None

    counts = await asyncio.gather(*(count(*t) for t in todo))
    for (url, platform, config), jobs in zip(todo, counts, strict=True):
        if jobs is None:
            found.skipped["unreadable"] += 1
            continue
        if jobs == 0:
            found.skipped["no jobs in India"] += 1
            continue
        name = display_name(platform, config, url)
        if why := excluded(platform, name, jobs):
            found.skipped[why] += 1
            continue
        base = slug = slugify(name) or slugify(host_of(url))
        n = 1
        while slug in slugs:
            n += 1
            slug = f"{base}-{platform}" if n == 2 else f"{base}-{platform}-{n - 1}"
        slugs.add(slug)
        found.rows.append(BoardRow(slug, name, url, platform, config))
    return found
