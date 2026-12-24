"""Phenom: the search widget's JSON, filtered to India; the job page for each unseen job's text."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Set as AbstractSet
from typing import Any
from urllib.parse import urlsplit

from jobs.adapters._board import detail, needs_text, with_facts
from jobs.listing import Listing, Record
from lynxlib.documents.dom import parse_dom
from lynxlib.documents.embedded import schema_nodes
from lynxlib.fetch import AsyncFetcher, build, expect, read_pages, split_url

PAGE = 100
CAP = 10_000  # bounds a nonsense total
MARKER = "phApp.ddo = "
INDIA = ["India", "INDIA", "IND"]  # each site has one spelling, matched letter by letter
_SEARCH_PATH = re.compile(r"(.*/(?:global|[a-z]{2})/[a-z]{2})/search-results/?")


def match(url: str) -> dict[str, Any] | None:
    """Only a search page is unmistakable: /<country or global>/<language>/search-results."""
    parts, host, _ = split_url(url)
    found = _SEARCH_PATH.fullmatch(parts.path)
    return {"base": f"https://{host}{found.group(1)}"} if host and found else None


async def _search(
    config: dict[str, Any], http: AsyncFetcher, offset: int, size: int
) -> tuple[list[Any], int]:
    parts = urlsplit(config["base"])
    body: dict[str, Any] = {
        "ddoKey": "refineSearch",
        "from": offset,
        "size": size,
        "jobs": True,
        "selected_fields": {"country": INDIA},
    }
    segs = [s for s in parts.path.split("/") if s]
    if len(segs) >= 2:
        body |= {"country": segs[-2], "lang": f"{segs[-1]}_{segs[-2]}"}
    reply = await http.post_json(f"{parts.scheme}://{parts.netloc}/widgets", body)
    result = expect(reply, "refineSearch", dict)
    total = expect(result, "totalHits", int)
    jobs = expect(expect(result, "data", dict), "jobs", list) if total else []
    return jobs, total


def _page_text(page: str) -> str | None:
    """The job's HTML from the page's own data, else from its schema.org JobPosting."""
    if (i := page.find(MARKER)) >= 0:
        try:
            ddo, _ = json.JSONDecoder().raw_decode(page, page.index("{", i))
            text = ddo["jobDetail"]["data"]["job"]["description"]
            if isinstance(text, str) and text.strip():
                return text
        except (ValueError, KeyError, TypeError, RecursionError):
            pass
    text = next(schema_nodes(parse_dom(page), "JobPosting"), {}).get("description")
    return text if isinstance(text, str) and text.strip() else None


async def fetch(config: dict[str, Any], http: AsyncFetcher, known: AbstractSet[str]) -> Listing:
    base = config["base"].rstrip("/")
    items, _, complete = await read_pages(lambda o: _search(config, http, o, PAGE), PAGE, CAP)

    def listed(job: Any) -> tuple[Record, dict[str, Any]]:
        aid = str(job["jobId"])
        places = job.get("multi_location") or []
        rec: Record = {"ats_id": aid, "title": job["title"], "url": f"{base}/job/{aid}"}
        for key, value in (
            ("location", "; ".join(places) if places else job.get("location")),
            ("posted_date", job.get("postedDate")),
            ("job_type", job.get("type")),
            ("experience_level", job.get("experienceLevel") or job.get("Experience_Level")),
        ):
            if value:
                rec[key] = value
        return rec, {"Department": job.get("department"), "Category": job.get("category")}

    async def read(rec: Record, facts: dict[str, Any]) -> Record:
        if needs_text(rec, known):
            page = await detail(http.get_text(rec["url"]))
            if page is not None:
                rec["description"] = with_facts(_page_text(page), facts)
        return rec

    unique = {rec["ats_id"]: (rec, facts) for rec, facts in build(items, listed)}
    return Listing(list(await asyncio.gather(*(read(*x) for x in unique.values()))), complete)


async def probe(config: dict[str, Any], http: AsyncFetcher) -> int:
    return (await _search(config, http, 0, 1))[1]
