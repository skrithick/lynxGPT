"""MyNextHire: the careers page's own list call, then one call for each unseen job's HTML text."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Set as AbstractSet
from typing import Any
from urllib.parse import quote

from jobs.adapters._board import detail, needs_text
from jobs.listing import Listing, Record
from lynxlib.documents import parse_country
from lynxlib.fetch import AsyncFetcher, FetchError, build, split_url


def match(url: str) -> dict[str, Any] | None:
    _, host, _ = split_url(url)
    tenant, _, domain = host.partition(".")
    if domain != "mynexthire.com" or tenant in ("www", "app", "api"):
        return None
    return {"tenant": tenant}


def _job_url(tenant: str, req_id: int) -> str:
    """The careers page reads which job to show from `p`: base64 of this JSON."""
    context = {
        "pageType": "jd",
        "cvSource": "careers",
        "reqId": req_id,
        "requester": {"id": "", "code": "", "name": ""},
        "page": "careers",
        "bufilter": -1,
    }
    packed = base64.b64encode(json.dumps(context, separators=(",", ":")).encode()).decode()
    return f"https://{tenant}.mynexthire.com/employer/jobs?p={quote(packed, safe='')}"


def _text(value: object) -> str | None:
    """`jdDisplay` is HTML or plain text, and on some boards base64 of either."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return base64.b64decode(value, validate=True).decode()
    except ValueError:
        return value


def _location(job: dict[str, Any]) -> str:
    named = str(job.get("location") or "").replace("/", "; ")
    if parse_country(named, prefer="IN") == "IN":
        return named
    addresses = (str(s.get("address") or "") for s in job.get("locationList") or [])
    if any(parse_country(a, prefer="IN") == "IN" for a in addresses):
        return f"{named}; India" if named else "India"
    return named


async def _list(config: dict[str, Any], http: AsyncFetcher) -> list[tuple[Record, int, str | None]]:
    """(record, reqId, the list's own plain text) for each job in India."""
    data = await http.post_json(
        f"https://{config['tenant']}.mynexthire.com/employer/careers/reqlist/get",
        {"source": "careers", "code": "", "filterByBuId": -1},
    )
    if not isinstance(data, dict) or "reqDetailsBOList" not in data:
        raise FetchError("not a job listing: no `reqDetailsBOList`")
    jobs = data["reqDetailsBOList"] or []  # null on a board with no openings
    if not isinstance(jobs, list):
        raise FetchError("not a job listing: `reqDetailsBOList` is no list")

    def record(job: Any) -> tuple[Record, int, str | None] | None:
        location = _location(job)
        if parse_country(location, prefer="IN") != "IN":
            return None
        req_id = int(job["reqId"])
        rec: Record = {
            "ats_id": str(req_id),
            "title": job["reqTitle"],
            "url": _job_url(config["tenant"], req_id),
            "location": location,
        }
        if job.get("approvedOn"):
            rec["posted_date"] = job["approvedOn"]
        if job.get("employmentType"):
            rec["job_type"] = job["employmentType"]
        if high := job.get("expMax"):
            rec["experience_level"] = f"{float(job.get('expMin') or 0):g}-{float(high):g} years"
        return rec, req_id, _text(job.get("jdDisplay"))

    return build(jobs, record)


async def fetch(config: dict[str, Any], http: AsyncFetcher, known: AbstractSet[str]) -> Listing:
    api = f"https://{config['tenant']}.mynexthire.com/employer/careers/req/get"

    async def read(rec: Record, req_id: int, plain: str | None) -> Record:
        if needs_text(rec, known):
            body = {"reqId": req_id, "source": "careers", "code": ""}
            data = await detail(http.post_json(api, body))
            job = data.get("reqDetailsBO") if isinstance(data, dict) else None
            text = _text(job.get("jdDisplay")) if isinstance(job, dict) else None
            if text or plain:
                rec["description"] = text or plain
        return rec

    return Listing(list(await asyncio.gather(*(read(*x) for x in await _list(config, http)))))


async def probe(config: dict[str, Any], http: AsyncFetcher) -> int:
    return len(await _list(config, http))
