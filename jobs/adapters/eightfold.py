"""Eightfold (pcsx): a paged India search, one detail call for each unseen job."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Set as AbstractSet
from datetime import UTC, datetime
from html import unescape
from typing import Any
from urllib.parse import parse_qs

from jobs.adapters._board import detail, needs_text, with_facts
from jobs.listing import Listing, Record
from lynxlib.documents import parse_country
from lynxlib.fetch import AsyncFetcher, FetchError, build, expect, read_pages, split_url

PAGE = 10
CAP = 10_000  # bounds a nonsense total
# the careers page names its tenant; the host can't (morganstanley.eightfold.ai)
DOMAIN = re.compile(r'"domain":\s*"([\w.-]+)"')


def match(url: str) -> dict[str, Any] | None:
    parts, host, _ = split_url(url)
    name = host.removesuffix(".eightfold.ai")
    if name == host or name in ("www", "app", "static"):
        return None
    domain = parse_qs(parts.query).get("domain", [None])[0]
    return {"host": host, **({"domain": domain} if domain else {})}


async def _domain(config: dict[str, Any], http: AsyncFetcher) -> str:
    if domain := config.get("domain"):
        return str(domain)
    url = f"https://{config['host']}/careers"
    found = DOMAIN.search(unescape(await http.get_text(url)))
    if not found:
        raise FetchError(f"{url} names no tenant domain")
    return found.group(1)


async def _page(http: AsyncFetcher, host: str, domain: str, start: int) -> tuple[list[Any], int]:
    reply = await http.get_json(
        f"https://{host}/api/pcsx/search", {"domain": domain, "location": "India", "start": start}
    )
    data = expect(reply, "data", dict)
    return expect(data, "positions", list), expect(data, "count", int)


async def fetch(config: dict[str, Any], http: AsyncFetcher, known: AbstractSet[str]) -> Listing:
    host = config["host"]
    domain = await _domain(config, http)
    items, _, complete = await read_pages(lambda s: _page(http, host, domain, s), PAGE, CAP)

    def listed(job: Any) -> tuple[Record, dict[str, Any]] | None:
        location = "; ".join(job.get("locations") or [])
        if parse_country(location, prefer="IN") != "IN":  # the server's filter is fuzzy
            return None
        rec: Record = {
            "ats_id": str(job["id"]),
            "title": job["name"],
            "url": f"https://{host}{job['positionUrl']}",
            "location": location,
        }
        if ts := job.get("postedTs"):
            rec["posted_date"] = datetime.fromtimestamp(ts, UTC).isoformat()
        return rec, {"Department": job.get("department")}

    async def read(rec: Record, facts: dict[str, Any]) -> Record:
        if needs_text(rec, known):
            reply = await detail(
                http.get_json(
                    f"https://{host}/api/pcsx/position_details",
                    {"domain": domain, "position_id": rec["ats_id"]},
                )
            )
            data = reply.get("data") if isinstance(reply, dict) else None
            if isinstance(data, dict):
                body = data.get("jobDescription")
                rec["description"] = with_facts(body if isinstance(body, str) else None, facts)
        return rec

    unique = {rec["ats_id"]: (rec, facts) for rec, facts in build(items, listed)}
    return Listing(list(await asyncio.gather(*(read(*x) for x in unique.values()))), complete)


async def probe(config: dict[str, Any], http: AsyncFetcher) -> int:
    """The server's own count for India, which its fuzzy filter can overstate."""
    return (await _page(http, config["host"], await _domain(config, http), 0))[1]
