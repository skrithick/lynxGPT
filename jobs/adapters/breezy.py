"""Breezy HR: `/json` lists the board; each unseen job's page carries its text as JSON-LD."""

from __future__ import annotations

import asyncio
from collections.abc import Set as AbstractSet
from typing import Any

from jobs.adapters._board import detail
from jobs.listing import Listing, Record
from lynxlib.documents.dom import outer_html, parse_dom
from lynxlib.documents.embedded import schema_nodes
from lynxlib.fetch import AsyncFetcher, FetchError, build, split_url


def _description(page: str) -> str | None:
    """The JobPosting's text; some pages have none and only show the description block."""
    root = parse_dom(page)
    if text := next(schema_nodes(root, "JobPosting"), {}).get("description"):
        return str(text)
    for node in root.xpath('//div[@class="description"]')[:1]:
        return outer_html(node)
    return None


def match(url: str) -> dict[str, Any] | None:
    _, host, _ = split_url(url)
    tenant, _, domain = host.partition(".")
    if domain != "breezy.hr" or tenant in ("www", "app", "api"):
        return None
    return {"tenant": tenant}


def _record(job: Any) -> Record | None:
    spots = job.get("locations") or [job.get("location") or {}]
    places = []
    for spot in spots:
        if (spot.get("country") or {}).get("id") != "IN":
            continue
        places.append(f"{spot['city']}, India" if spot.get("city") else "India")
        if spot.get("is_remote") and (spot.get("remote_details") or {}).get("value") == "remote":
            places.append("Remote")
    if not places:
        return None
    rec: Record = {
        "ats_id": str(job["id"]),
        "title": job["name"],
        "url": str(job["url"]),
        "location": "; ".join(dict.fromkeys(places)),
    }
    for key, value in (
        ("posted_date", job.get("published_date")),
        ("job_type", (job.get("type") or {}).get("name")),
        ("salary_text", job.get("salary")),
        ("company", (job.get("company") or {}).get("name")),
    ):
        if value:
            rec[key] = value
    return rec


async def _list(config: dict[str, Any], http: AsyncFetcher) -> list[Record]:
    data = await http.get_json(f"https://{config['tenant']}.breezy.hr/json")
    if not isinstance(data, list):
        raise FetchError("not a job listing: Breezy sent no array")
    return build(data, _record)


async def fetch(config: dict[str, Any], http: AsyncFetcher, known: AbstractSet[str]) -> Listing:
    async def read(rec: Record) -> Record:
        if rec["ats_id"] not in known:
            page = await detail(http.get_text(rec["url"]))
            if page and (text := _description(page)):
                rec["description"] = text
        return rec

    return Listing(list(await asyncio.gather(*map(read, await _list(config, http)))))


async def probe(config: dict[str, Any], http: AsyncFetcher) -> int:
    return len(await _list(config, http))
