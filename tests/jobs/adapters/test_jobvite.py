from __future__ import annotations

import json

import httpx
import pytest

from jobs.adapters import jobvite
from jobs.http import open_http
from jobs.settings import JobSettings
from lynxlib.fetch import AsyncFetcher, FetchError


def row(aid: str, location: str) -> str:
    return (
        f'<tr><td class="jv-job-list-name"><a href="/n/job/{aid}">Engineer</a></td>'
        f'<td class="jv-job-list-location">{location}</td></tr>'
    )


def board(rows: str, total: int) -> str:
    return (
        f'<article class="jv-page-body"><table class="jv-job-list">{rows}</table>'
        f'<div class="jv-pagination-text">\n1-50 of {total}  </div></article>'
    )


SEVERAL = '<div class="jv-meta">\n 2 Locations\n</div>'
META = (
    '<p class="jv-job-detail-meta">Sales<span class="jv-inline-separator"></span>\n Austin,\n Texas'
    '<span class="jv-inline-separator"></span>\n Bangalore,\n India\n'
    '<span class="jv-inline-separator"></span>Req.Num.: 1</p>'
)
LD = {"@type": "JobPosting", "description": "<p>Text</p>", "datePosted": "2026-10-08"}
PAGES = [
    board(row("a", "Gurgaon,\n India") + row("b", "Manila, Philippines"), 51),
    board(row("c", SEVERAL), 51),
]


def client(calls: list[str] | None = None) -> AsyncFetcher:
    def handler(req: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(req.url.path)
        if req.url.path.endswith("/search"):
            return httpx.Response(200, text=PAGES[int(req.url.params["p"])])
        if req.url.path.endswith("/a"):
            ld = f'<script type="application/ld+json">{json.dumps(LD)}</script>'
            return httpx.Response(200, text=f"<html>{ld}</html>")
        # a custom template: no JSON-LD
        body = f'<html>{META}<div class="jv-job-detail-description"><p>Do</p></div></html>'
        return httpx.Response(200, text=body)

    return open_http(JobSettings(_env_file=None), transport=httpx.MockTransport(handler))


def test_match() -> None:
    assert jobvite.match("https://jobs.jobvite.com/nutanix/job/x") == {"company": "nutanix"}
    assert jobvite.match("https://jobs.jobvite.com/careers/abt/jobs") == {"company": "abt"}


async def test_pages_and_details() -> None:
    a, c = (await jobvite.fetch({"company": "n"}, client(), set())).records
    assert a["location"] == "Gurgaon, India" and a["description"] == "<p>Text</p>"
    assert a["posted_date"] == "2026-10-08"
    assert c["location"] == "Bangalore, India" and "<p>Do</p>" in c["description"]


async def test_known_jobs_open_only_the_unnamed_places() -> None:
    calls: list[str] = []
    a, c = (await jobvite.fetch({"company": "n"}, client(calls), {"a", "c"})).records
    assert "description" not in a and "description" not in c
    assert "/n/job/a" not in calls and "/n/job/c" in calls
    assert await jobvite.probe({"company": "n"}, client()) == 1


async def test_unknown_board() -> None:
    http = open_http(
        JobSettings(_env_file=None),
        transport=httpx.MockTransport(lambda _: httpx.Response(200, text="<html>Support</html>")),
    )
    with pytest.raises(FetchError):
        await jobvite.fetch({"company": "gone"}, http, set())
