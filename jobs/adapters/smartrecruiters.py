"""SmartRecruiters: a paged list filtered to India, one detail call for each unseen job."""

from __future__ import annotations

import asyncio
from collections.abc import Set as AbstractSet
from typing import Any

from jobs.adapters._board import detail, needs_text, with_facts
from jobs.listing import Listing, Record
from lynxlib.fetch import AsyncFetcher, build, expect, read_pages, split_url

PAGE = 100
CAP = 20_000  # no India board comes near; bounds a nonsense total
SECTIONS = ("companyDescription", "jobDescription", "qualifications", "additionalInformation")


def match(url: str) -> dict[str, Any] | None:
    _, host, segs = split_url(url)
    if host == "api.smartrecruiters.com":
        segs = segs[2:] if segs[:2] == ["v1", "companies"] else []
    elif host not in ("jobs.smartrecruiters.com", "careers.smartrecruiters.com"):
        return None
    elif segs[:2] == ["oneclick-ui", "company"]:
        segs = segs[2:]
    return {"company": segs[0]} if segs else None


def _api(config: dict[str, Any]) -> str:
    return f"https://api.smartrecruiters.com/v1/companies/{config['company']}/postings"


async def _page(http: AsyncFetcher, api: str, offset: int, limit: int) -> tuple[list[Any], int]:
    data = await http.get_json(api, {"limit": limit, "offset": offset, "country": "in"})
    return expect(data, "content", list), expect(data, "totalFound", int)


def _location(loc: dict[str, Any]) -> str | None:
    text = loc.get("fullLocation") or ", ".join(
        x for x in (loc.get("city"), loc.get("region"), loc.get("country")) if x
    )
    if loc.get("remote"):
        text = f"{text}, Remote" if text else "Remote"
    return text or None


def _description(data: dict[str, Any]) -> str | None:
    sections = (data.get("jobAd") or {}).get("sections") or {}
    parts = [
        f"<h3>{s.get('title') or ''}</h3>{s['text']}"
        for name in SECTIONS
        if (s := sections.get(name) or {}).get("text")
    ]
    return "\n".join(parts) or None


async def fetch(config: dict[str, Any], http: AsyncFetcher, known: AbstractSet[str]) -> Listing:
    api = _api(config)
    items, _, complete = await read_pages(lambda o: _page(http, api, o, PAGE), PAGE, CAP)

    def listed(job: Any) -> tuple[Record, dict[str, Any]]:
        aid = str(job["id"])
        rec: Record = {
            "ats_id": aid,
            "title": job["name"],
            "url": f"https://jobs.smartrecruiters.com/{config['company']}/{aid}",
        }
        for key, value in (
            ("location", _location(job.get("location") or {})),
            ("posted_date", job.get("releasedDate")),
            ("job_type", (job.get("typeOfEmployment") or {}).get("label")),
            ("experience_level", (job.get("experienceLevel") or {}).get("label")),
            ("company", (job.get("company") or {}).get("name")),
        ):
            if value:
                rec[key] = value
        facts = {
            "Department": (job.get("department") or {}).get("label"),
            "Function": (job.get("function") or {}).get("label"),
        }
        return rec, facts

    async def read(rec: Record, facts: dict[str, Any]) -> Record:
        if needs_text(rec, known):
            data = await detail(http.get_json(f"{api}/{rec['ats_id']}"))
            if isinstance(data, dict):
                made = build([data], _description)
                rec["description"] = with_facts(made[0] if made else None, facts)
        return rec

    unique = {rec["ats_id"]: (rec, facts) for rec, facts in build(items, listed)}
    return Listing(list(await asyncio.gather(*(read(*x) for x in unique.values()))), complete)


async def probe(config: dict[str, Any], http: AsyncFetcher) -> int:
    return (await _page(http, _api(config), 0, 1))[1]
