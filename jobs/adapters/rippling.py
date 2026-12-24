"""Rippling: its public job board API (the hosted page's own API sits behind a bot check)."""

from __future__ import annotations

import asyncio
from collections.abc import Set as AbstractSet
from typing import Any

from jobs.adapters._board import LOCALE, detail, with_facts
from jobs.listing import Listing, Record
from lynxlib.documents import parse_country
from lynxlib.fetch import AsyncFetcher, FetchError, build, split_url

API = "https://api.rippling.com/platform/api/ats/v1/board"


def match(url: str) -> dict[str, Any] | None:
    _, host, segs = split_url(url)
    if host == "api.rippling.com":
        segs = segs[4:] if segs[:4] == ["platform", "api", "ats", "v1"] else []
        segs = segs[1:] if segs[:1] == ["board"] else []
    elif host != "ats.rippling.com":
        return None
    elif segs[:1] and LOCALE.fullmatch(segs[0]):
        segs = segs[1:]
    return {"slug": segs[0]} if segs else None


async def _list(config: dict[str, Any], http: AsyncFetcher) -> list[Record]:
    data = await http.get_json(f"{API}/{config['slug']}/jobs")
    if not isinstance(data, list):
        raise FetchError("not a job listing: Rippling sent no array")
    # The list repeats a job once for each of its places.
    jobs: dict[str, tuple[Any, dict[str, None]]] = {}

    def add(job: Any) -> None:
        places = jobs.setdefault(str(job["uuid"]), (job, {}))[1]
        if label := (job.get("workLocation") or {}).get("label"):
            places[str(label)] = None

    build(data, add)

    def record(item: tuple[str, tuple[Any, dict[str, None]]]) -> Record | None:
        aid, (job, places) = item
        location = "; ".join(places)
        if parse_country(location, prefer="IN") != "IN":
            return None
        return {"ats_id": aid, "title": job["name"], "url": job["url"], "location": location}

    return build(jobs.items(), record)


def _pay(ranges: list[Any]) -> str | None:
    """The rupee ranges; ranges in other currencies are for the job's places abroad."""
    found = [
        f"INR {r['rangeStart']:.0f}-{r['rangeEnd']:.0f} per {str(r.get('frequency')).lower()}"
        for r in ranges
        if r.get("currency") == "INR"
    ]
    return "; ".join(dict.fromkeys(found)) or None


def _add_detail(rec: Record, job: dict[str, Any]) -> None:
    text = job.get("description") or {}
    body = "".join(text.get(part) or "" for part in ("company", "role")) or None
    facts = {
        "Employment type": (job.get("employmentType") or {}).get("id"),
        "Pay": _pay(job.get("payRangeDetails") or []),
    }
    if body:
        rec["description"] = with_facts(body, facts)
    if job.get("createdOn"):
        rec["posted_date"] = job["createdOn"]


async def fetch(config: dict[str, Any], http: AsyncFetcher, known: AbstractSet[str]) -> Listing:
    async def read(rec: Record) -> Record:
        if rec["ats_id"] not in known:
            data = await detail(http.get_json(f"{API}/{config['slug']}/jobs/{rec['ats_id']}"))
            if isinstance(data, dict):
                build([data], lambda job: _add_detail(rec, job))
        return rec

    return Listing(list(await asyncio.gather(*map(read, await _list(config, http)))))


async def probe(config: dict[str, Any], http: AsyncFetcher) -> int:
    return len(await _list(config, http))
