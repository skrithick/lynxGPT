from __future__ import annotations

import base64
import json
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from jobs.adapters import mynexthire
from jobs.http import open_http
from jobs.settings import JobSettings
from lynxlib.fetch import AsyncFetcher, FetchError, HttpError


def job(req_id: int, location: str) -> dict[str, Any]:
    return {
        "reqId": req_id,
        "reqTitle": "Data Engineer 3",
        "expMin": 6.0,
        "expMax": 9.0,
        "location": location,
        "jdDisplay": "About us:\nplain text",
        "approvedOn": "2026-12-17T09:49:26.484+0000",
        "employmentType": "full-time",
        "locationList": [{"office": location, "address": location}],
    }


def client(listing: Any, detail_status: int = 200) -> AsyncFetcher:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("reqlist/get"):
            status = 402 if "errorMessage" in listing else 200
            return httpx.Response(status, json=listing)
        assert json.loads(req.content)["reqId"] == 1
        html = base64.b64encode(b"<p>Full text</p>").decode()
        return httpx.Response(detail_status, json={"reqDetailsBO": {"jdDisplay": html}})

    return open_http(JobSettings(_env_file=None), transport=httpx.MockTransport(handler))


def test_match() -> None:
    assert mynexthire.match("https://coindcx.mynexthire.com/employer/jobs") == {"tenant": "coindcx"}
    assert mynexthire.match("https://www.mynexthire.com/") is None


async def test_records() -> None:
    jobs = [job(1, "Bangalore/Mumbai"), job(2, "Pune"), job(3, "Dubai"), {"location": "Pune"}]
    http = client({"reqDetailsBOList": jobs})
    new, old = (await mynexthire.fetch({"tenant": "x"}, http, {"2"})).records
    assert new["location"] == "Bangalore; Mumbai" and new["experience_level"] == "6-9 years"
    assert new["description"] == "<p>Full text</p>" and "description" not in old
    packed = parse_qs(urlsplit(new["url"]).query)["p"][0]
    assert json.loads(base64.b64decode(packed))["reqId"] == 1


async def test_failed_detail_keeps_the_list_text() -> None:
    http = client({"reqDetailsBOList": [job(1, "Pune")]}, detail_status=404)
    (rec,) = (await mynexthire.fetch({"tenant": "x"}, http, set())).records
    assert rec["description"] == "About us:\nplain text"


async def test_empty_expired_and_changed() -> None:
    assert await mynexthire.probe({"tenant": "x"}, client({"reqDetailsBOList": None})) == 0
    with pytest.raises(HttpError):
        await mynexthire.probe({"tenant": "x"}, client({"errorMessage": "expired"}))
    with pytest.raises(FetchError):
        await mynexthire.probe({"tenant": "x"}, client({"other": []}))
