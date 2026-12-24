from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from jobs.adapters import detect, lever
from jobs.http import open_http
from jobs.settings import JobSettings
from lynxlib.fetch import AsyncFetcher, FetchError

POSTINGS = json.loads((Path(__file__).parent / "fixtures/lever_paytm.json").read_text("utf-8"))
BOARD = {"slug": "paytm"}


def serve(data: Any, calls: list[httpx.Request] | None = None) -> AsyncFetcher:
    async def nosleep(_: float) -> None: ...

    def handler(req: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(req)
        return httpx.Response(200, json=data)

    return open_http(JobSettings(), transport=httpx.MockTransport(handler), sleep=nosleep)


def test_match() -> None:
    assert detect("https://jobs.lever.co/paytm/abc") == ("lever", BOARD)
    assert detect("https://jobs.eu.lever.co/x") == ("lever", {"slug": "x", "region": "eu"})
    assert lever.match("https://jobs.lever.co/") is None


async def test_records_and_salary() -> None:
    paid = {
        **POSTINGS[0],
        "lists": [{"text": "You will", "content": "<li>Sell</li>"}],
        "salaryRange": {"min": 1e6, "max": 2e6, "currency": "INR", "interval": "per-year-salary"},
    }
    calls: list[httpx.Request] = []
    res = await lever.fetch(BOARD, serve([paid, "junk", {}], calls), frozenset())
    assert str(calls[0].url) == "https://api.lever.co/v0/postings/paytm?mode=json"
    (rec,) = res.records
    assert rec["ats_id"] == POSTINGS[0]["id"] and rec["job_type"] == "Full-time Employment"
    assert rec["salary_text"] == "INR 1000000-2000000 per-year-salary"
    assert "<li>" in rec["description"] and rec["posted_date"].startswith("2026-")


async def test_known_probe_and_eu() -> None:
    calls: list[httpx.Request] = []
    res = await lever.fetch({**BOARD, "region": "eu"}, serve(POSTINGS, calls), {POSTINGS[0]["id"]})
    assert calls[0].url.host == "api.eu.lever.co"
    assert "description" not in res.records[0]
    assert await lever.probe(BOARD, serve(POSTINGS)) == len(res.records)


async def test_wrong_shape_raises() -> None:
    with pytest.raises(FetchError):
        await lever.fetch(BOARD, serve({"ok": False}), frozenset())
