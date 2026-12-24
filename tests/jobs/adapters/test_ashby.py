from __future__ import annotations

from typing import Any

import httpx
import pytest

from jobs.adapters import ashby
from jobs.http import open_http
from jobs.settings import JobSettings
from lynxlib.fetch import AsyncFetcher, FetchError

US = {"postalAddress": {"addressCountry": "United States"}}
INDIA = {"postalAddress": {"addressLocality": "Hyderabad", "addressCountry": "India"}}


def job(aid: str, location: str, address: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {
        "id": aid,
        "title": "Product Support Specialist",
        "location": location,
        "address": address,
        "secondaryLocations": [],
        "employmentType": "FullTime",
        "workplaceType": "Hybrid",
        "isListed": True,
        "publishedAt": "2026-11-03T05:42:34.757+00:00",
        "jobUrl": f"https://jobs.ashbyhq.com/notion/{aid}",
        "descriptionHtml": "<h1>Who We Are</h1><p>Notion</p>",
        **extra,
    }


def client(reply: Any) -> AsyncFetcher:
    return open_http(
        JobSettings(_env_file=None),
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=reply)),
    )


def test_match() -> None:
    assert ashby.match("https://jobs.ashbyhq.com/airspace-intelligence.com/abc") == {
        "org": "airspace-intelligence.com"
    }
    assert ashby.match("https://api.ashbyhq.com/posting-api/job-board/x") == {"org": "x"}
    assert ashby.match("https://jobs.lever.co/x") is None


async def test_india_known_and_salary() -> None:
    pay = {"scrapeableCompensationSalarySummary": "$81K - $87K"}
    second = {"location": "Remote - South", "address": INDIA}
    jobs = [
        job("us", "New York", US),
        job("in", "Hyderabad, India", INDIA),
        job(
            "two",
            "New York",
            US,
            secondaryLocations=[second],
            compensation=pay,
            shouldDisplayCompensationOnJobPostings=True,
        ),
        {"isListed": True, "location": "Pune"},  # malformed
    ]
    got = await ashby.fetch({"org": "notion"}, client({"jobs": jobs}), {"in"})
    known, new = got.records
    assert "description" not in known and new["description"].startswith("<h1>")
    assert new["location"] == "New York; Remote - South, India"
    assert new["salary_text"] == "$81K - $87K"


async def test_changed_reply_is_not_an_empty_board() -> None:
    with pytest.raises(FetchError):
        await ashby.fetch({"org": "x"}, client({"postings": []}), set())
