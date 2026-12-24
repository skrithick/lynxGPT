"""Greenhouse: one call returns the whole board."""

from __future__ import annotations

import html
from collections.abc import Set as AbstractSet
from typing import Any
from urllib.parse import parse_qs

from jobs.listing import Listing, Record
from lynxlib.documents import parse_country
from lynxlib.fetch import AsyncFetcher, build, expect, split_url

_BOARD_HOSTS = frozenset(
    f"{name}{region}.greenhouse.io" for name in ("boards", "job-boards") for region in ("", ".eu")
)


def match(url: str) -> dict[str, Any] | None:
    parts, host, segs = split_url(url)
    token = None
    if host == "boards-api.greenhouse.io":
        token = segs[2] if segs[:2] == ["v1", "boards"] and len(segs) > 2 else None
    elif host in _BOARD_HOSTS and segs:
        # an embed names the board in `for`; its `token` is a job id
        token = parse_qs(parts.query).get("for", [None])[0] if segs[0] == "embed" else segs[0]
    return {"token": token} if token else None


async def _read(
    config: dict[str, Any], http: AsyncFetcher, known: AbstractSet[str] | None
) -> Listing:
    token = config["token"]
    data = await http.get_json(
        f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs", {"content": "true"}
    )

    def record(job: Any) -> Record | None:
        names = [
            (job.get("location") or {}).get("name"),
            *(o.get("location") for o in job.get("offices") or []),
        ]
        # location.name may already list the offices ("Bengaluru, India; Mumbai, India")
        places = (p.strip() for n in names if n for p in n.split(";"))
        location = "; ".join(dict.fromkeys(p for p in places if p))
        if parse_country(location, prefer="IN") != "IN":
            return None
        aid = str(job["id"])
        rec: Record = {
            "ats_id": aid,
            "title": job["title"],
            "url": job["absolute_url"],
            "location": location,
        }
        if posted := job.get("first_published") or job.get("updated_at"):
            rec["posted_date"] = posted
        if name := job.get("company_name"):
            rec["company"] = name
        if known is not None and aid not in known:
            rec["description"] = html.unescape(job.get("content") or "") or None
        return rec

    return Listing(build(expect(data, "jobs", list), record))


async def fetch(config: dict[str, Any], http: AsyncFetcher, known: AbstractSet[str]) -> Listing:
    return await _read(config, http, known)


async def probe(config: dict[str, Any], http: AsyncFetcher) -> int:
    return len((await _read(config, http, None)).records)
