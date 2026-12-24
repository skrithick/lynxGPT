"""CareerPuck: one public call returns the whole board, texts included."""

from __future__ import annotations

import html
from collections.abc import Set as AbstractSet
from typing import Any

from jobs.listing import Listing, Record
from lynxlib.documents import parse_country
from lynxlib.fetch import AsyncFetcher, build, expect, split_url


def match(url: str) -> dict[str, Any] | None:
    _, host, segs = split_url(url)
    if host == "app.careerpuck.com":
        segs = segs[1:] if segs[:1] == ["job-board"] else []
    elif host == "api.careerpuck.com":
        segs = segs[3:] if segs[:3] == ["v1", "public", "job-boards"] else []
    else:
        return None
    return {"slug": segs[0]} if segs else None


def _record(job: Any, company: str | None, known: AbstractSet[str]) -> Record | None:
    if job.get("status", "public") != "public":
        return None
    offices = [o.get("name") for o in job.get("offices") or []]
    location = "; ".join(dict.fromkeys(p for p in [job.get("location"), *offices] if p))
    if parse_country(location, prefer="IN") != "IN":
        return None
    if job.get("workplaceType") == "remote":
        location += "; Remote"
    aid = str(job["permalink"])
    rec: Record = {
        "ats_id": aid,
        "title": job["title"],
        "url": job["publicUrl"],
        "location": location,
    }
    for key, value in (
        ("posted_date", job.get("postedAt")),
        ("job_type", job.get("workType")),
        ("salary_text", job.get("salaryDescription")),
        ("company", company),
    ):
        if value:
            rec[key] = value
    if aid not in known:
        text = job.get("content") or ""
        # Some source systems hand CareerPuck their HTML escaped.
        rec["description"] = html.unescape(text) if text.lstrip().startswith("&lt;") else text
    return rec


async def fetch(config: dict[str, Any], http: AsyncFetcher, known: AbstractSet[str]) -> Listing:
    data = await http.get_json(f"https://api.careerpuck.com/v1/public/job-boards/{config['slug']}")
    jobs = expect(data, "jobs", list)
    profile = data.get("employerProfile")
    company = profile.get("name") if isinstance(profile, dict) else None
    return Listing(build(jobs, lambda job: _record(job, company, known)))


async def probe(config: dict[str, Any], http: AsyncFetcher) -> int:
    return len((await fetch(config, http, frozenset())).records)
