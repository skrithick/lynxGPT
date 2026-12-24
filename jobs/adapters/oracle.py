"""Oracle Recruiting Cloud (Candidate Experience): a paged India finder, detail for new jobs."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Set as AbstractSet
from html import unescape
from typing import Any

from jobs.adapters._board import detail, needs_text, with_facts
from jobs.listing import Listing, Record
from lynxlib.documents import squash
from lynxlib.fetch import AsyncFetcher, FetchError, build, expect, read_pages, split_url

PAGE = 200
CAP = 10_000  # Oracle returns nothing past this many rows of one query
# Past the cap the query is split by posting age: under 30 days, and over (ids 30 and 31).
# shortcut: a half over the cap is left incomplete, split it by category when one gets there.
AGE_FACETS = ("30", "31")
TEXT = ("ExternalDescriptionStr", "ExternalResponsibilitiesStr", "ExternalQualificationsStr")
_SITE_PATH = re.compile(r"/hcmUI/CandidateExperience/[^/]+/sites/([\w-]+)", re.I)
_SITE_QUERY = re.compile(r"siteNumber=([\w-]+)")
_SITE_NAME = re.compile(r'<meta property="og:site_name" content="([^"]*)"')
_FILLER = re.compile(r"\b(?:careers?(?: at)?|site|page|jobs)\b|[®™]|\\u00ae", re.I)


def match(url: str) -> dict[str, Any] | None:
    parts, host, _ = split_url(url)
    if not host.endswith(".oraclecloud.com"):
        return None
    found = _SITE_PATH.search(parts.path) or _SITE_QUERY.search(parts.query)
    return {"host": host, "site": found.group(1)} if found else None


async def _search(
    config: dict[str, Any], http: AsyncFetcher, offset: int, limit: int, extra: str = ""
) -> dict[str, Any]:
    # the finder's ';' and ',' are literal, so the URL is built by hand and no params are passed
    url = (
        f"https://{config['host']}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
        "?onlyData=true&expand=requisitionList.secondaryLocations"
        f"&finder=findReqs;siteNumber={config['site']},facetsList=ORGANIZATIONS,limit={limit},"
        f"location=India,{extra}sortBy=POSTING_DATES_DESC,offset={offset}"
    )
    items = expect(await http.get_json(url), "items", list)
    if not items or not isinstance(items[0], dict):
        raise FetchError("not a job listing: Oracle sent no search result")
    return items[0]


async def _read(
    config: dict[str, Any], http: AsyncFetcher
) -> tuple[list[Any], dict[str, Any], bool]:
    """Every requisition, the first reply (for its facets), and whether all were read."""
    head: dict[str, Any] = {}

    def getter(extra: str) -> Any:
        async def get(offset: int) -> tuple[list[Any], int]:
            item = await _search(config, http, offset, PAGE, extra)
            if not extra and not offset:
                head.update(item)
            return expect(item, "requisitionList", list), expect(item, "TotalJobsCount", int)

        return get

    reqs, total, complete = await read_pages(getter(""), PAGE, CAP)
    if total > CAP:
        complete = True
        for age in AGE_FACETS:
            more, _, whole = await read_pages(
                getter(f"selectedPostingDatesFacet={age},"), PAGE, CAP
            )
            reqs += more
            complete = complete and whole
    return reqs, head, complete


async def _company(config: dict[str, Any], http: AsyncFetcher, head: dict[str, Any]) -> str | None:
    """The employer's name: the careers site's own, else the one organization behind the jobs."""
    page = await detail(
        http.get_text(
            f"https://{config['host']}/hcmUI/CandidateExperience/en/sites/{config['site']}/jobs"
        )
    )
    if found := _SITE_NAME.search(page or ""):
        name = unescape(found.group(1))
        short = squash(_FILLER.sub(" ", name)).strip(" -|")
        if short and "candidate experience" not in name.lower():
            return short
    for org in head.get("organizationsFacet") or []:
        try:
            if org["TotalCount"] >= 0.9 * head["TotalJobsCount"]:
                return str(org["Name"])
        except (KeyError, TypeError):
            continue
    return None


async def fetch(config: dict[str, Any], http: AsyncFetcher, known: AbstractSet[str]) -> Listing:
    host, site = config["host"], config["site"]
    template = (
        config.get("job_url")
        or f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{{Id}}"
    )
    reqs, head, complete = await _read(config, http)
    company = await _company(config, http, head) if reqs else None

    def listed(req: Any) -> tuple[Record, str | None]:
        aid = str(req["Id"])
        places = [
            req.get("PrimaryLocation"),
            *(s.get("Name") for s in req.get("secondaryLocations") or []),
        ]
        if req.get("WorkplaceTypeCode") == "ORA_REMOTE":
            places.append("Remote")
        rec: Record = {
            "ats_id": aid,
            "title": req["Title"],
            "url": template.replace("{Id}", aid),
        }
        for key, value in (
            ("location", "; ".join(dict.fromkeys(p for p in places if p))),
            ("posted_date", req.get("PostedDate")),
            ("job_type", req.get("JobSchedule")),
            ("company", company),
        ):
            if value:
                rec[key] = value
        return rec, req.get("ShortDescriptionStr")

    async def read(rec: Record, short: str | None) -> Record:
        if not needs_text(rec, known):
            return rec
        reply = await detail(
            http.get_json(
                f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
                f'?onlyData=true&expand=all&finder=ById;Id="{rec["ats_id"]}",siteNumber={site}'
            )
        )
        items = reply.get("items") if isinstance(reply, dict) else None
        if not isinstance(items, list) or not items or not isinstance(items[0], dict):
            return rec
        d = items[0]
        # Organization and Corporate description are the employer's blurb, the same on every job,
        # so a job with nothing but those has no text.
        body = "\n".join(v for k in TEXT if isinstance(v := d.get(k), str) and v)
        rec["description"] = with_facts(
            body or d.get("ShortDescriptionStr") or short,
            {
                "Category": d.get("Category"),
                "Function": d.get("JobFunction"),
                "Schedule": d.get("JobSchedule"),
                "Workplace": d.get("WorkplaceType"),
                "Education": d.get("StudyLevel"),
            },
        )
        return rec

    unique = {rec["ats_id"]: (rec, short) for rec, short in build(reqs, listed)}
    return Listing(list(await asyncio.gather(*(read(*x) for x in unique.values()))), complete)


async def probe(config: dict[str, Any], http: AsyncFetcher) -> int:
    return int(expect(await _search(config, http, 0, 1), "TotalJobsCount", int))
