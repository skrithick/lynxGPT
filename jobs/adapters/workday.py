"""Workday: a paged list API, with a detail call only for unseen jobs."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterator
from collections.abc import Set as AbstractSet
from typing import Any
from urllib.parse import parse_qsl

from jobs.adapters._board import GONE, LOCALE, detail, with_facts
from jobs.listing import Known, Listing, Record
from lynxlib.documents import parse_country
from lynxlib.fetch import AsyncFetcher, FetchError, build, expect, read_pages, split_url

PAGE = 20  # Workday rejects larger pages
CAP = 2000  # Workday stops paging, and caps the total it reports, at this many results
COVERED = 0.98  # of the expected jobs; boards change while they are read
MANY_PLACES = re.compile(r"\d+ Locations?")  # the list's stand-in for several places
_HOST = re.compile(r"([\w-]+)\.wd\d+\.myworkdayjobs\.com")
_SHARED_HOST = re.compile(r"wd\d+\.myworkdaysite\.com")
_FACET_ID = re.compile(r"[0-9a-f]{32}")  # other query parameters (source=...) would be refused

CLOSED = (403, *GONE)  # "permission denied" is a job closed since; what refuses us is a 429

Facets = dict[str, list[str]]


def match(url: str) -> dict[str, Any] | None:
    parts, host, segs = split_url(url)
    if len(segs) > 1 and LOCALE.fullmatch(segs[0]):
        segs = segs[1:]
    tenant = found.group(1) if (found := _HOST.fullmatch(host)) else None
    if (found or _SHARED_HOST.fullmatch(host)) and segs[:2] == ["wday", "cxs"]:
        tenant, segs = (segs[2], segs[3:]) if len(segs) > 3 else (None, [])
    elif _SHARED_HOST.fullmatch(host) and segs[:1] == ["recruiting"] and len(segs) > 2:
        tenant, segs = segs[1], segs[2:]
    if not tenant or not segs or segs[0] in ("job", "wday"):
        return None
    facets: Facets = {}
    for key, value in parse_qsl(parts.query):
        if _FACET_ID.fullmatch(value):
            facets.setdefault(key, []).append(value)
    config: dict[str, Any] = {"host": host, "tenant": tenant, "site": segs[0]}
    return config | ({"facets": facets} if facets else {"country": "India"})


def _api(config: dict[str, Any]) -> str:
    return f"https://{config['host']}/wday/cxs/{config['tenant']}/{config['site']}"


def _job_base(config: dict[str, Any]) -> str:
    host, site = config["host"], config["site"]
    if _SHARED_HOST.fullmatch(host):
        return f"https://{host}/recruiting/{config['tenant']}/{site}"
    return f"https://{host}/{site}"


async def _page(
    http: AsyncFetcher, api: str, facets: Facets, offset: int, search: str = ""
) -> dict[str, Any]:
    body = {"appliedFacets": facets, "limit": PAGE, "offset": offset, "searchText": search}
    reply = await http.post_json(f"{api}/jobs", body)
    expect(reply, "jobPostings", list)
    return dict(reply)


def _facet_values(facets: Any) -> Iterator[tuple[str, list[dict[str, Any]]]]:
    """(parameter, [{id, descriptor, count}]) for every facet, descending into grouped ones."""
    for f in facets if isinstance(facets, list) else []:
        if not isinstance(f, dict):
            continue
        values = [v for v in f.get("values") or [] if isinstance(v, dict)]
        if values and "id" not in values[0]:
            yield from _facet_values(values)
        elif values and "facetParameter" in f:
            yield f["facetParameter"], [v for v in values if "id" in v]


def _count(value: dict[str, Any]) -> int:
    n = value.get("count")
    return n if isinstance(n, int) else 0


# Also the names of American towns, which many boards write without the state.
_SHARED_NAME = re.compile(r"\b(?:salem|delhi|madras|calcutta|bombay)\b", re.I)


def _surely_india(text: str) -> bool:
    if parse_country(text, prefer="IN") != "IN":
        return False
    return "india" in text.lower() or not _SHARED_NAME.search(text)


def india_facets(facets: Any) -> list[tuple[Facets, int]]:
    """The tenant's own India filters and how many jobs each holds, best first.

    The value named "India", in a country facet before a location tree; then the location values
    that are places in India. Some tenants show a filter that finds nothing, hence the others.
    """
    named: list[tuple[int, Facets, int]] = []
    places: list[tuple[int, Facets]] = []
    for param, values in _facet_values(facets):
        for v in values:
            if str(v.get("descriptor", "")).strip().lower() == "india":
                named.append(
                    (0 if "country" in param.lower() else 1, {param: [v["id"]]}, _count(v))
                )
        if "location" in param.lower():
            here = [v for v in values if parse_country(str(v.get("descriptor", ""))) == "IN"]
            if any(_surely_india(str(v.get("descriptor", ""))) for v in here):
                places.append((sum(map(_count, here)), {param: [v["id"] for v in here]}))
    named.sort(key=lambda x: x[0])
    places.sort(key=lambda x: x[0], reverse=True)
    return [(f, n) for _, f, n in named] + [(f, n) for n, f in places]


async def _list(
    http: AsyncFetcher, api: str, facets: Facets, first: dict[str, Any]
) -> tuple[list[Any], bool]:
    """The postings for the facets, up to the cap, and whether all were read. `first` is page 1."""

    async def get(offset: int) -> tuple[list[Any], int]:
        if not offset:
            return first["jobPostings"], expect(first, "total", int)
        # later pages carry no total
        return (await _page(http, api, facets, offset))["jobPostings"], 0

    postings, total, complete = await read_pages(get, PAGE, CAP)
    return postings, complete and total < CAP


def _split_by(available: Any, applied: Facets, expected: int) -> tuple[str, list[dict[str, Any]]]:
    """The unused facet to split a capped query on: one holding every job, in the smallest parts."""
    best: tuple[tuple[bool, int], str, list[dict[str, Any]]] | None = None
    for param, values in _facet_values(available):
        if param in applied or len(values) < 2:
            continue
        counts = [_count(v) for v in values]
        key = (sum(counts) < expected * COVERED, max(counts))
        if best is None or key < best[0]:
            best = key, param, values
    return (best[1], best[2]) if best else ("", [])


async def _every(
    http: AsyncFetcher, api: str, facets: Facets, expected: int
) -> tuple[list[Any], bool]:
    """All postings for the facets, splitting again and again while a query hits the cap."""
    first = await _page(http, api, facets, 0)
    total = expect(first, "total", int)
    if total < CAP:
        return await _list(http, api, facets, first)
    expected = max(expected, total)
    param, values = _split_by(first.get("facets"), facets, expected)
    parts = await asyncio.gather(
        *(_every(http, api, {**facets, param: [v["id"]]}, _count(v)) for v in values)
    )
    postings = [p for part, _ in parts for p in part]
    if len(_paths(postings)) < expected * COVERED:  # some have no value to split by
        postings += (await _list(http, api, facets, first))[0]
    return postings, bool(values) and len(_paths(postings)) >= expected * COVERED


def _paths(postings: list[Any]) -> set[str]:
    return {str(p.get("externalPath")) for p in postings if isinstance(p, dict)}


def _maybe_india(job: dict[str, Any]) -> bool:
    text = str(job.get("locationsText") or "")
    return parse_country(text, prefer="IN") == "IN" or bool(MANY_PLACES.fullmatch(text))


def _with_country(location: str, country: str) -> str:
    """Names the country unless the place does. "Ennore, TN" alone would be in Tennessee."""
    same = parse_country(location) == parse_country(country)
    return location if same else f"{location}, {country}"


async def fetch(config: dict[str, Any], http: AsyncFetcher, known: AbstractSet[str]) -> Listing:
    api, job_base = _api(config), _job_base(config)
    if facets := config.get("facets"):
        filters = [(facets, 0)]
    else:
        filters = india_facets((await _page(http, api, {}, 0)).get("facets"))
    unfiltered = not filters
    postings: list[Any] = []
    for facets, expected in filters or [({}, 0)]:
        postings, complete = await _every(http, api, facets, expected)
        if postings:
            break
    if not postings and any(n for _, n in filters):
        raise FetchError(f"not a job listing: {filters[0][1]} jobs in India counted, none sent")

    def listed(job: Any) -> tuple[str, Record] | None:
        # without an India filter, drop what the list already places elsewhere
        if unfiltered and not _maybe_india(job):
            return None
        path = job["externalPath"]
        aid = path.rsplit("_", 1)[1] if "_" in path else str((job.get("bulletFields") or [path])[0])
        rec: Record = {"ats_id": aid, "title": job["title"], "url": f"{job_base}{path}"}
        if posted := job.get("postedOn"):
            rec["posted_date"] = posted
        if location := job.get("locationsText"):
            # the board's own India filter returned it, so "DLF CYBERCITY 12B" is in India
            sure = not unfiltered and not MANY_PLACES.fullmatch(location)
            rec["location"] = _with_country(location, "India") if sure else location
        return path, rec

    async def read(path: str, rec: Record) -> Record:
        new = rec["ats_id"] not in known
        if not new:
            if not MANY_PLACES.fullmatch(str(rec.get("location") or "")):
                return rec
            # the list says "2 Locations", and only the job's page names them
            if isinstance(known, Known) and (stored := known.places.get(rec["ats_id"])):
                rec["location"] = stored
                return rec
        reply = await detail(http.get_json(f"{api}{path}"), gone=CLOSED)
        info = reply.get("jobPostingInfo") if isinstance(reply, dict) else None
        if not isinstance(info, dict):
            return rec
        more = info.get("additionalLocations")
        first, country = info.get("location"), info.get("country")
        country_name = country.get("descriptor") if isinstance(country, dict) else None
        if isinstance(first, str) and isinstance(country_name, str):
            # "SALEM RDC - 5639" is not in Tamil Nadu
            elsewhere = parse_country(country_name) != "IN"
            first = f"{first}, {country_name}" if elsewhere else _with_country(first, country_name)
        places = [first, *(more if isinstance(more, list) else [])]
        if named := "; ".join(p for p in places if isinstance(p, str) and p):
            rec["location"] = named
        if new:
            body = info.get("jobDescription")
            rec["description"] = with_facts(
                body if isinstance(body, str) else None,
                {"Time type": info.get("timeType"), "Remote type": info.get("remoteType")},
            )
        return rec

    unique = {rec["ats_id"]: (path, rec) for path, rec in build(postings, listed)}
    return Listing(list(await asyncio.gather(*(read(*x) for x in unique.values()))), complete)


async def probe(config: dict[str, Any], http: AsyncFetcher) -> int:
    api = _api(config)
    if facets := config.get("facets"):
        return int(expect(await _page(http, api, facets, 0), "total", int))
    first = await _page(http, api, {}, 0)
    if found := india_facets(first.get("facets")):
        return found[0][1]
    # No India filter at all: count what a search for it shows. "2 Locations" doesn't count here,
    # or every large American board would seem to have jobs in India.
    shown = await _page(http, api, {}, 0, search="India")
    return sum(
        _surely_india(str(j.get("locationsText") or ""))
        for j in shown["jobPostings"]
        if isinstance(j, dict)
    )
