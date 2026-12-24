"""Lever: one call returns the whole board as a bare array."""

from __future__ import annotations

from collections.abc import Set as AbstractSet
from datetime import UTC, datetime
from typing import Any

from jobs.listing import Listing, Record
from lynxlib.documents import parse_country
from lynxlib.fetch import AsyncFetcher, FetchError, build, split_url


def match(url: str) -> dict[str, Any] | None:
    _, host, segs = split_url(url)
    if host in ("api.lever.co", "api.eu.lever.co"):
        segs = segs[2:] if segs[:2] == ["v0", "postings"] else []
    elif host not in ("jobs.lever.co", "jobs.eu.lever.co"):
        return None
    if not segs:
        return None
    return {"slug": segs[0], **({"region": "eu"} if ".eu." in host else {})}


def _location(job: dict[str, Any]) -> str:
    cats = job.get("categories") or {}
    places = [cats.get("location"), *(cats.get("allLocations") or [])]
    location = "; ".join(dict.fromkeys(p for p in places if p))
    if job.get("country") == "IN" and parse_country(location, prefer="IN") != "IN":
        location = f"{location}; India" if location else "India"
    if location and job.get("workplaceType") == "remote":
        location += "; Remote"
    return location


def _description(job: dict[str, Any]) -> str | None:
    parts = [job.get("description") or job.get("descriptionPlain") or ""]
    parts += [
        f"<h3>{x.get('text') or ''}</h3><ul>{x.get('content') or ''}</ul>"
        for x in job.get("lists") or []
    ]
    parts.append(job.get("additional") or job.get("additionalPlain") or "")
    return "".join(parts) or None


def _salary(job: dict[str, Any]) -> str | None:
    s = job.get("salaryRange")
    if not s or s.get("min") is None or s.get("max") is None:
        return None
    return f"{s.get('currency', '')} {s['min']:.0f}-{s['max']:.0f} {s.get('interval', '')}".strip()


async def _read(
    config: dict[str, Any], http: AsyncFetcher, known: AbstractSet[str] | None
) -> Listing:
    host = "api.eu.lever.co" if config.get("region") == "eu" else "api.lever.co"
    data = await http.get_json(f"https://{host}/v0/postings/{config['slug']}", {"mode": "json"})
    if not isinstance(data, list):
        raise FetchError("not a job listing: Lever sent no array")

    def record(job: Any) -> Record | None:
        location = _location(job)
        if parse_country(location, prefer="IN") != "IN":
            return None
        aid = str(job["id"])
        rec: Record = {
            "ats_id": aid,
            "title": job["text"],
            "url": job["hostedUrl"],
            "location": location,
        }
        if ms := job.get("createdAt"):
            rec["posted_date"] = datetime.fromtimestamp(ms / 1000, UTC).isoformat()
        if commitment := (job.get("categories") or {}).get("commitment"):
            rec["job_type"] = commitment
        if salary := _salary(job):
            rec["salary_text"] = salary
        if known is not None and aid not in known:
            rec["description"] = _description(job)
        return rec

    return Listing(build(data, record))


async def fetch(config: dict[str, Any], http: AsyncFetcher, known: AbstractSet[str]) -> Listing:
    return await _read(config, http, known)


async def probe(config: dict[str, Any], http: AsyncFetcher) -> int:
    return len((await _read(config, http, None)).records)
