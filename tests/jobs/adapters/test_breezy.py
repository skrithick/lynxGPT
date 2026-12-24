from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from jobs.adapters import breezy
from jobs.http import open_http
from jobs.settings import JobSettings
from lynxlib.fetch import AsyncFetcher, FetchError


def job(aid: str, country: str, city: str) -> dict[str, Any]:
    spot = {
        "country": {"id": country},
        "city": city,
        "is_remote": True,
        "remote_details": {"value": "hybrid"},
    }
    return {
        "id": aid,
        "name": "Engineer",
        "url": f"https://stake.breezy.hr/p/{aid}",
        "published_date": "2026-11-26T06:05:27.718Z",
        "type": {"id": "fullTime", "name": "Full-Time"},
        "location": spot,
        "locations": [spot],
        "salary": "",
        "company": {"name": "Stake"},
    }


def client(jobs: Any, page: str, calls: list[str] | None = None) -> AsyncFetcher:
    def handler(req: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(req.url.path)
        if req.url.path == "/json":
            return httpx.Response(200, json=jobs)
        return httpx.Response(200, text=page)

    return open_http(JobSettings(_env_file=None), transport=httpx.MockTransport(handler))


def test_match() -> None:
    assert breezy.match("https://47-degrees.breezy.hr/p/abc") == {"tenant": "47-degrees"}
    assert breezy.match("https://breezy.hr/pricing") is None


async def test_details_only_for_new_indian_jobs() -> None:
    posting = {"@type": "JobPosting", "description": "<p>About the role</p>"}
    page = f'<script type="application/ld+json">{json.dumps(posting)}</script>'
    jobs = [job("new", "IN", "Pune"), job("old", "IN", "Pune"), job("au", "AU", "Sydney"), 7]
    calls: list[str] = []
    got = await breezy.fetch({"tenant": "stake"}, client(jobs, page, calls), {"old"})
    new, old = got.records
    assert new["location"] == "Pune, India" and new["company"] == "Stake"
    assert new["description"] == "<p>About the role</p>"
    assert "description" not in old and "salary_text" not in old
    assert calls == ["/json", "/p/new"]


async def test_page_without_json_ld() -> None:
    page = '<html><body><div class="description"><p>Do things</p></div></body></html>'
    got = await breezy.fetch({"tenant": "s"}, client([job("a", "IN", "Pune")], page), set())
    assert "<p>Do things</p>" in got.records[0]["description"]


async def test_not_a_list() -> None:
    with pytest.raises(FetchError):
        await breezy.probe({"tenant": "s"}, client({"error": "x"}, ""))
