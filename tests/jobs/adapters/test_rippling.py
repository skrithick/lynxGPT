from __future__ import annotations

from typing import Any

import httpx

from jobs.adapters import rippling
from jobs.http import open_http
from jobs.settings import JobSettings
from lynxlib.fetch import AsyncFetcher


def row(uuid: str, place: str) -> dict[str, Any]:
    url = f"https://ats.rippling.com/rippling/jobs/{uuid}"
    return {"uuid": uuid, "name": "Engineer", "url": url, "workLocation": {"label": place}}


DETAIL = {
    "description": {"company": "<p>About</p>", "role": "<p>The role</p>"},
    "employmentType": {"label": "SALARIED_FT", "id": "Salaried, full-time"},
    "createdOn": "2026-09-29T11:33:08-07:00",
    "payRangeDetails": [
        {"currency": "INR", "rangeStart": 1e6, "rangeEnd": 2e6, "frequency": "YEAR"},
        {"currency": "USD", "rangeStart": 1.0, "rangeEnd": 2.0, "frequency": "YEAR"},
    ],
}


def client() -> AsyncFetcher:
    rows = [row("a", "Austin, TX"), row("a", "Bangalore, India"), row("b", "WV"), {}]

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=rows if req.url.path.endswith("/jobs") else DETAIL)

    return open_http(JobSettings(_env_file=None), transport=httpx.MockTransport(handler))


def test_match() -> None:
    assert rippling.match("https://ats.rippling.com/en-GB/aegis/jobs/1") == {"slug": "aegis"}
    api = "https://api.rippling.com/platform/api/ats/v1/board/aegis/jobs"
    assert rippling.match(api) == {"slug": "aegis"}


async def test_places_are_merged() -> None:
    (rec,) = (await rippling.fetch({"slug": "rippling"}, client(), set())).records
    assert rec["location"] == "Austin, TX; Bangalore, India"
    assert rec["description"].startswith("<p>About</p><p>The role</p>")
    assert "INR 1000000-2000000 per year" in rec["description"]
    assert "USD" not in rec["description"]
    (known,) = (await rippling.fetch({"slug": "rippling"}, client(), {"a"})).records
    assert "description" not in known
