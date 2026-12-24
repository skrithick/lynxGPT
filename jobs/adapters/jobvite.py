"""Jobvite: the board's HTML search pages, 50 rows each, then each unseen job's page."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Set as AbstractSet
from typing import Any

from jobs.adapters._board import detail
from jobs.listing import Listing, Record
from lynxlib.documents import parse_country, squash
from lynxlib.documents.dom import outer_html, parse_dom
from lynxlib.documents.embedded import schema_nodes
from lynxlib.fetch import AsyncFetcher, FetchError, build, read_pages, split_url

SITE = "https://jobs.jobvite.com"
PAGE = 50
CAP = 5_000
_TOTAL = re.compile(r"\d+\s*-\s*\d+\s+of\s+([\d,]+)")
_SEVERAL = re.compile(r"\d+ Locations?")


def match(url: str) -> dict[str, Any] | None:
    _, host, segs = split_url(url)
    if host != "jobs.jobvite.com":
        return None
    if segs[:1] == ["careers"]:
        segs = segs[1:]
    return {"company": segs[0]} if segs else None


def _has(name: str) -> str:
    return f'contains(concat(" ", normalize-space(@class), " "), " {name} ")'


async def _page(http: AsyncFetcher, company: str, offset: int) -> tuple[list[Any], int]:
    page = await http.get_text(f"{SITE}/{company}/search", {"p": offset // PAGE})
    root = parse_dom(page)
    # An unknown board redirects to a support page, which has no such article.
    if not root.xpath(f"//*[{_has('jv-page-body')}]"):
        raise FetchError("not a job listing: not a Jobvite board page")
    rows = root.xpath(f"//tr[td[{_has('jv-job-list-name')}]]")
    total = _TOTAL.search(
        squash(" ".join(root.xpath(f"//*[{_has('jv-pagination-text')}]//text()")))
    )
    return rows, int(total[1].replace(",", "")) if total else len(rows)


def _row(row: Any) -> tuple[Record, str]:
    link = row.xpath(f"td[{_has('jv-job-list-name')}]//a[@href]")[0]
    path = link.get("href").split("?")[0].rstrip("/")
    cells = row.xpath(f"td[{_has('jv-job-list-location')}]")
    rec: Record = {
        "ats_id": path.rsplit("/", 1)[1],
        "title": squash(link.text_content()),
        "url": f"{SITE}{path}",
    }
    return rec, squash(cells[0].text_content()) if cells else ""


async def _rows(
    config: dict[str, Any], http: AsyncFetcher
) -> tuple[list[tuple[Record, str]], bool]:
    """Every job as (record, its location cell), and whether all pages were read."""
    rows, _, complete = await read_pages(lambda o: _page(http, config["company"], o), PAGE, CAP)
    return build(rows, _row), complete


def _places(root: Any) -> str:
    """The Indian places in the line under a job's title: "category | city, country | ..."."""
    found: list[str] = []
    for meta in root.xpath(f"//*[{_has('jv-job-detail-meta')}]")[:1]:
        parts = [meta.text, *(child.tail for child in meta)]
        found = [s for p in parts if parse_country(s := squash(p or ""), prefer="IN") == "IN"]
    return "; ".join(dict.fromkeys(s for s in found if not s.startswith("Req")))


def _description(root: Any, posting: dict[str, Any]) -> str | None:
    if text := posting.get("description"):
        return str(text)
    for node in root.xpath(f"//*[{_has('jv-job-detail-description')}]")[:1]:
        return outer_html(node)
    return None


async def fetch(config: dict[str, Any], http: AsyncFetcher, known: AbstractSet[str]) -> Listing:
    rows, complete = await _rows(config, http)
    lost = False

    async def read(rec: Record, cell: str) -> Record | None:
        nonlocal lost
        # "3 Locations" names no place, so those jobs are opened even when their text is known.
        several = bool(_SEVERAL.fullmatch(cell))
        if not several:
            if parse_country(cell, prefer="IN") != "IN":
                return None
            rec["location"] = cell
            if rec["ats_id"] in known:
                return rec
        page = await detail(http.get_text(rec["url"]))
        if not page or not page.strip():
            lost = lost or several
            return None if several else rec
        root = parse_dom(page)
        if several:
            if not (places := _places(root)):
                return None
            rec["location"] = places
        if rec["ats_id"] not in known:
            posting = next(schema_nodes(root, "JobPosting"), {})
            if text := _description(root, posting):
                rec["description"] = text
            if posting.get("datePosted"):
                rec["posted_date"] = posting["datePosted"]
        return rec

    unique = {rec["ats_id"]: (rec, cell) for rec, cell in rows}
    records = await asyncio.gather(*(read(*x) for x in unique.values()))
    return Listing([r for r in records if r], complete and not lost)


async def probe(config: dict[str, Any], http: AsyncFetcher) -> int:
    # shortcut: "N Locations" rows are not opened, so they are not counted; open some of them if
    # boards with India jobs probe as 0
    rows, _ = await _rows(config, http)
    return sum(parse_country(cell, prefer="IN") == "IN" for _, cell in rows)
