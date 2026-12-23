"""Platforms whose findings need no model: Workday, Phenom and Eightfold.

Each serves many sites the same way, which a model rarely records correctly.
"""

from __future__ import annotations

import re
from html import unescape
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from lynxlib.agent.findings import Findings
from lynxlib.agent.task import ScrapeTask

LOCALE = re.compile(r"[a-z]{2}(-[A-Za-z]{2})?")
WORKDAY_PAGE = 20  # Workday rejects larger pages
EIGHTFOLD_PAGE = 10  # what /api/pcsx/search returns per page
PHENOM_MARKER = "phApp.ddo = "
# The platforms' own paths and keys, exactly as they serve them
WORKDAY_LIST = "/jobs"
PHENOM_ITEMS = "eagerLoadRefineSearch.data.jobs"
PHENOM_LINK = "/job/{jobId}/{title_slug}"


def _fields(task: ScrapeTask, known: dict[str, Any]) -> dict[str, Any]:
    """What a platform has of the task's fields."""
    names = {f.name for f in task.fields}
    return {k: v for k, v in known.items() if k in names}


def workday(url: str, task: ScrapeTask) -> Findings | None:
    """https://<tenant>.wdN.myworkdayjobs.com[/<locale>]/<site>?<facet>=<id>... -> its JSON API."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if not host.endswith(".myworkdayjobs.com"):
        return None
    segments = [s for s in parts.path.split("/") if s and not LOCALE.fullmatch(s)]
    if not segments:
        return None
    tenant, site = host.split(".")[0], segments[0]
    facets: dict[str, list[str]] = {}
    for key, value in parse_qsl(parts.query):
        facets.setdefault(key, []).append(value)
    api = f"https://{host}/wday/cxs/{tenant}/{site}"
    f = Findings(strategy="api", listing_url=url, allowed_domains=[host])
    f.api.endpoint = api + WORKDAY_LIST
    f.api.method = "POST"
    f.api.post_body = {
        "appliedFacets": facets,
        "limit": WORKDAY_PAGE,
        "offset": 0,
        "searchText": "",
    }
    f.api.items_path = "jobPostings"
    f.api.title_key = "title"
    f.api.url_template = f"https://{host}/{site}" + "{externalPath}"
    f.api.field_keys = _fields(task, {"location": "locationsText", "posted_date": "postedOn"})
    p = f.pagination
    p.kind, p.param, p.start, p.page_size = "offset_param", "offset", 0, WORKDAY_PAGE
    p.in_body = True
    # "2 Locations" in the list; the record's own endpoint names them, and has the description
    detail = _fields(
        task,
        {"location": ["jobPostingInfo.location", "jobPostingInfo.additionalLocations"]},
    )
    if task.text_field:
        detail[task.text_field] = "jobPostingInfo.jobDescription"
    if detail:
        f.detail.api_url = api + "{externalPath}"
        f.detail.api_fields = detail
    f.notes = "Workday site: findings set by the platform reader."
    return f


def phenom(url: str, html: str | None, task: ScrapeTask) -> Findings | None:
    """Phenom sites embed the first page of results as JSON (phApp.ddo) in the HTML."""
    if not html or PHENOM_MARKER not in html or "eagerLoadRefineSearch" not in html:
        return None
    parts = urlsplit(url)
    path = parts.path.split("/search-results")[0].rstrip("/")  # e.g. /us/en
    f = Findings(strategy="html", listing_url=url, allowed_domains=[parts.hostname or ""])
    f.html.embedded = {
        "marker": PHENOM_MARKER,
        "items_path": PHENOM_ITEMS,
        "title_key": "title",
        "url_template": f"{parts.scheme}://{parts.netloc}{path}" + PHENOM_LINK,
        "fields": _fields(
            task,
            {
                "location": ["location", "multi_location"],
                "posted_date": "postedDate",
                "job_type": "type",
                "experience_level": "experienceLevel",
            },
        ),
    }
    f.detail.page = task.text_field is not None
    p = f.pagination
    p.kind, p.param, p.start, p.page_size = "offset_param", "from", 0, 10
    f.notes = "Phenom site: findings set by the platform reader."
    return f


def eightfold(url: str, html: str | None, task: ScrapeTask) -> Findings | None:
    """Eightfold sites (<host>/careers?...) list records from /api/pcsx/search, 10 a page."""
    if not html or "pcsxConfig" not in html:
        return None
    parts = urlsplit(url)
    host = parts.hostname or ""
    # the page's config names its tenant; the host can't (tenant.eightfold.ai)
    tenant = re.search(r'"domain": "([\w.-]+)"', unescape(html))
    domain = tenant.group(1) if tenant else ".".join(host.split(".")[-2:])
    query = [(k, v) for k, v in parse_qsl(parts.query) if k not in ("domain", "start")]
    api = f"{parts.scheme}://{parts.netloc}/api/pcsx"
    f = Findings(strategy="api", listing_url=url, allowed_domains=[host])
    f.api.endpoint = f"{api}/search?" + urlencode([("domain", domain), *query, ("start", "0")])
    f.api.items_path = "data.positions"
    f.api.title_key = "name"
    f.api.url_key = "positionUrl"
    f.api.field_keys = _fields(task, {"location": "locations"})
    if task.text_field:
        f.detail.api_url = f"{api}/position_details?domain={domain}" + "&position_id={id}"
        f.detail.api_fields = {task.text_field: "data.jobDescription"}
    p = f.pagination
    p.kind, p.param, p.start, p.page_size = "offset_param", "start", 0, EIGHTFOLD_PAGE
    f.notes = "Eightfold site: findings set by the platform reader."
    return f


def _phenom_total(html: str) -> int | None:
    m = re.search(r'"eagerLoadRefineSearch"\s*:\s*\{[^{}]*?"totalHits"\s*:\s*(\d+)', html)
    return int(m.group(1)) if m else None


def known_platform(url: str, html: str | None, task: ScrapeTask) -> Findings | None:
    """Findings from the task's recipe or a recognised platform; None means: explore."""
    found = (
        (task.recipe(url) if task.recipe else None)
        or workday(url, task)
        or phenom(url, html, task)
        or eightfold(url, html, task)
    )
    if found is not None and html and found.html.embedded:
        found.displayed_count = _phenom_total(html)
    return found
