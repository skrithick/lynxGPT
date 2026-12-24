"""Taleo Enterprise career sections: the search page's REST call, then each unseen job's page."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Set as AbstractSet
from typing import Any
from urllib.parse import quote, unquote

from jobs.adapters._board import detail
from jobs.listing import Listing, Record
from lynxlib.documents import parse_country
from lynxlib.fetch import AsyncFetcher, FetchError, build, expect, read_pages, split_url

PAGE = 25
CAP = 5_000
_PORTAL = re.compile(r"portalNo\s*:\s*'(\d+)'")
# The job page hands its HTML fields to a script as '!*!' + percent-encoded text.
_HTML_FIELD = re.compile(r"'!\*!((?:[^'\\]|\\.)*)'", re.S)


def match(url: str) -> dict[str, Any] | None:
    _, host, segs = split_url(url)
    tenant, _, domain = host.partition(".")
    # *.tbe.taleo.net is Taleo Business Edition, another product.
    if domain != "taleo.net" or segs[:1] != ["careersection"]:
        return None
    section = segs[1] if len(segs) > 2 else ""
    return None if section == "rest" else {"tenant": tenant, "section": section}


def _base(config: dict[str, Any]) -> str:
    section = f"/{config['section']}" if config.get("section") else ""
    return f"https://{config['tenant']}.taleo.net/careersection{section}"


async def _portal(config: dict[str, Any], http: AsyncFetcher) -> str:
    page = await http.get_text(f"{_base(config)}/jobsearch.ftl", {"lang": "en"})
    if not (found := _PORTAL.search(page)):
        raise FetchError("not a job listing: the career section is unavailable or has no search")
    return found[1]


async def _search(
    config: dict[str, Any], http: AsyncFetcher, portal: str, page: int, places: list[str]
) -> dict[str, Any]:
    body: dict[str, Any] = {"pageNo": page}
    if places:
        chosen = [{"id": "LOCATION", "selectedValues": places}]
        body["filterSelectionParam"] = {"searchFilterSelections": chosen}
    host = f"https://{config['tenant']}.taleo.net"
    data = await http.post_json(
        f"{host}/careersection/rest/jobboard/searchjobs?lang=en&portal={portal}",
        body,
        headers={"tz": "GMT+05:30"},
    )
    expect(data, "requisitionList", list)
    expect(data, "pagingData", dict)
    return dict(data)


def _india_facet(data: dict[str, Any]) -> tuple[bool, dict[str, Any] | None]:
    """(whether the search has a location filter at all, its India entry)."""
    for facet in data.get("facetResults") or []:
        if isinstance(facet, dict) and facet.get("id") == "LOCATION":
            values = facet.get("facetValueResults") or []
            india = next(
                (v for v in values if isinstance(v, dict) and v.get("text") == "India"), None
            )
            return bool(values), india
    return False, None


def _places(job: dict[str, Any]) -> list[str]:
    columns = job.get("column") or []
    found: list[str] = []
    for index in job.get("locationsColumns") or []:
        value = columns[index]
        try:
            names = json.loads(value)
        except ValueError:
            names = value
        found += [str(n) for n in (names if isinstance(names, list) else [names]) if n]
    return found


def _record(job: Any, config: dict[str, Any], filtered: bool) -> Record | None:
    indian = [p for p in _places(job) if parse_country(p, prefer="IN") == "IN"]
    if not indian and not filtered:
        return None
    number = str(job.get("contestNo") or job["jobId"])
    return {
        "ats_id": str(job["jobId"]),
        "title": job["column"][0],
        "url": f"{_base(config)}/jobdetail.ftl?job={quote(number, safe='')}&lang=en",
        "location": "; ".join(indian) or "India",
    }


def _description(page: str) -> str | None:
    parts = [unquote(p.replace("\\'", "'")) for p in _HTML_FIELD.findall(page)]
    return "\n".join(p for p in parts if p.strip()) or None


async def fetch(config: dict[str, Any], http: AsyncFetcher, known: AbstractSet[str]) -> Listing:
    portal = await _portal(config, http)
    first = await _search(config, http, portal, 1, [])
    has_filter, india = _india_facet(first)
    if has_filter and india is None:
        return Listing([])
    chosen = [str(india["id"])] if india else []
    if chosen:
        first = await _search(config, http, portal, 1, chosen)

    async def page(offset: int) -> tuple[list[Any], int]:
        data = first
        if offset:
            data = await _search(config, http, portal, offset // PAGE + 1, chosen)
        total = data["pagingData"].get("totalCount")
        if not isinstance(total, int):
            raise FetchError("not a job listing: no `totalCount`")
        return data["requisitionList"], total

    items, total, complete = await read_pages(page, PAGE, CAP)
    if total and not items:
        raise FetchError(f"not a job listing: {total} jobs counted, none sent")
    if not chosen and items and not any(j.get("locationsColumns") for j in items if j):
        raise FetchError("not a job listing: neither a location filter nor a location column")
    records = build(items, lambda job: _record(job, config, bool(chosen)))

    async def read(rec: Record) -> Record:
        if rec["ats_id"] not in known:
            text = await detail(http.get_text(rec["url"]))
            if text and (body := _description(text)):
                rec["description"] = body
        return rec

    unique = {rec["ats_id"]: rec for rec in records}
    return Listing(list(await asyncio.gather(*map(read, unique.values()))), complete)


async def probe(config: dict[str, Any], http: AsyncFetcher) -> int:
    portal = await _portal(config, http)
    first = await _search(config, http, portal, 1, [])
    has_filter, india = _india_facet(first)
    if has_filter:
        return int(india.get("quantity") or 0) if india else 0
    return len((await fetch(config, http, frozenset())).records)
