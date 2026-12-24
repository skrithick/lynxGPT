"""SAP SuccessFactors: one feed holds every job with its text, whatever the site looks like.

The sites have addresses of their own, so boards.csv names the platform and `{"host": ...}`.
"""

from __future__ import annotations

import asyncio
import html
import re
from collections.abc import Set as AbstractSet
from typing import Any

from jobs.listing import Listing, Record
from lynxlib.documents import DocumentError, parse_country
from lynxlib.documents.feed import feed_items
from lynxlib.fetch import AsyncFetcher, FetchError, build

_COUNTRY = re.compile(r"[A-Z]{2}")
_CODE = re.compile(r"[A-Z]{3}-\w+|[\d -]+")  # "IND-33", a state; "600119", a post code


def match(url: str) -> dict[str, Any] | None:
    return None


def _place(location: str) -> str | None:
    """ "Chennai, IND-33, IN, 600119" as "Chennai, India"; None outside India."""
    parts = [p for part in location.split(",") if (p := part.strip()) and not _CODE.fullmatch(p)]
    if parts and _COUNTRY.fullmatch(parts[-1]):
        return ", ".join([*parts[:-1], "India"]) if parts[-1] == "IN" else None
    return ", ".join(parts) if parse_country(location, prefer="IN") == "IN" else None


def _record(item: dict[str, str], known: AbstractSet[str]) -> Record | None:
    location = item.get("location", "").strip()
    place = _place(location)
    if place is None:
        return None
    rec: Record = {
        "ats_id": item["id"],
        "title": item["title"].strip().removesuffix(f"({location})"),
        "url": item["link"],
        "location": place,
    }
    if rec["ats_id"] not in known:
        rec["description"] = html.unescape(item.get("description", ""))  # escaped twice
    return rec


async def fetch(config: dict[str, Any], http: AsyncFetcher, known: AbstractSet[str]) -> Listing:
    reply = await http.request("GET", f"https://{config['host']}/sitemal.xml")

    def read() -> list[Record]:
        return build(feed_items(reply.content), lambda item: _record(item, known))

    try:
        return Listing(await asyncio.to_thread(read))
    except DocumentError as exc:
        raise FetchError(f"not a job listing: {exc.message}") from exc
