from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from jobs.adapters import taleo
from jobs.http import open_http
from jobs.settings import JobSettings
from lynxlib.fetch import AsyncFetcher, FetchError

CONFIG = {"tenant": "x", "section": "ex"}
JOB_PAGE = "api.fillList('d', 'l', ['1','!*!%3Cp%3EDesign the applicant%27s network%3C/p%3E','']);"


def row(aid: str, place: str) -> dict[str, Any]:
    columns = ["Network Engineer", json.dumps([place]), "2027-01-13"]
    return {"jobId": aid, "contestNo": f"2026/{aid}", "column": columns, "locationsColumns": [1]}


def client(rows: list[Any], facet: list[dict[str, str]], total: int | None = None) -> AsyncFetcher:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("jobsearch.ftl"):
            return httpx.Response(200, text="portalNo: '8105100373'")
        if req.url.path.endswith("jobdetail.ftl"):
            return httpx.Response(200, text=JOB_PAGE)
        reply = {
            "requisitionList": rows,
            "facetResults": [{"id": "LOCATION", "facetValueResults": facet}],
            "pagingData": {"totalCount": len(rows) if total is None else total},
        }
        return httpx.Response(200, json=reply)

    return open_http(JobSettings(_env_file=None), transport=httpx.MockTransport(handler))


INDIA = [{"id": "370", "text": "India", "quantity": "20"}]


def test_match() -> None:
    assert taleo.match("https://x.taleo.net/careersection/ex/jobsearch.ftl") == CONFIG
    att = taleo.match("https://att.taleo.net/careersection/jobsearch.ftl")
    assert att == {"tenant": "att", "section": ""}
    assert taleo.match("https://phg.tbe.taleo.net/phg04/ats/careers/jobSearch.jsp") is None


async def test_india_filter_and_text() -> None:
    http = client([row("1", "India-Karnataka-Bangalore"), row("2", "Mexico"), {}], INDIA)
    first, second = (await taleo.fetch(CONFIG, http, {"2"})).records
    assert first["location"] == "India-Karnataka-Bangalore"
    assert first["url"].endswith("jobdetail.ftl?job=2026%2F1&lang=en")
    assert first["description"] == "<p>Design the applicant's network</p>"
    # the search was filtered to India, whatever the column says
    assert second["location"] == "India" and "description" not in second
    assert await taleo.probe(CONFIG, http) == 20


async def test_no_india_in_the_filter() -> None:
    http = client([row("1", "Austria")], [{"id": "1", "text": "Austria"}])
    assert (await taleo.fetch(CONFIG, http, set())).records == []


async def test_counted_but_not_sent() -> None:
    with pytest.raises(FetchError):
        await taleo.fetch(CONFIG, client([], INDIA, total=19), set())
