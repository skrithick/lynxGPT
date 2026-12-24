"""Ashby: the public posting API returns the whole board, texts included, in one call."""

from __future__ import annotations

from collections.abc import Set as AbstractSet
from typing import Any

from jobs.listing import Listing, Record
from lynxlib.documents import parse_country
from lynxlib.fetch import AsyncFetcher, build, expect, split_url


def match(url: str) -> dict[str, Any] | None:
    _, host, segs = split_url(url)
    if host == "api.ashbyhq.com":
        segs = segs[2:] if segs[:2] == ["posting-api", "job-board"] else []
    elif host != "jobs.ashbyhq.com":
        return None
    return {"org": segs[0]} if segs else None


def _place(spot: dict[str, Any]) -> str:
    """The place's name, with ", India" when only its postal address says so."""
    name = str(spot.get("location") or "")
    postal = (spot.get("address") or {}).get("postalAddress") or {}
    country = str(postal.get("addressCountry") or "")
    if parse_country(country) == "IN" and parse_country(name, prefer="IN") != "IN":
        return f"{name}, India" if name else "India"
    return name


def _record(job: Any, known: AbstractSet[str]) -> Record | None:
    if job.get("isListed") is False:
        return None
    spots = [job, *(job.get("secondaryLocations") or [])]
    places = [p for p in dict.fromkeys(_place(s) for s in spots) if p]
    location = "; ".join(places)
    if parse_country(location, prefer="IN") != "IN":
        return None
    if job.get("workplaceType") == "Remote":
        location += "; Remote"
    aid = str(job["id"])
    rec: Record = {
        "ats_id": aid,
        "title": job["title"],
        "url": job["jobUrl"],
        "location": location,
    }
    if job.get("publishedAt"):
        rec["posted_date"] = job["publishedAt"]
    if job.get("employmentType"):
        rec["job_type"] = job["employmentType"]
    pay = job.get("compensation") or {}
    shown = job.get("shouldDisplayCompensationOnJobPostings")
    if shown and (salary := pay.get("scrapeableCompensationSalarySummary")):
        rec["salary_text"] = salary
    if aid not in known:
        rec["description"] = job.get("descriptionHtml") or job.get("descriptionPlain")
    return rec


async def fetch(config: dict[str, Any], http: AsyncFetcher, known: AbstractSet[str]) -> Listing:
    data = await http.get_json(
        f"https://api.ashbyhq.com/posting-api/job-board/{config['org']}",
        {"includeCompensation": "true"},
    )
    return Listing(build(expect(data, "jobs", list), lambda job: _record(job, known)))


async def probe(config: dict[str, Any], http: AsyncFetcher) -> int:
    return len((await fetch(config, http, frozenset())).records)
