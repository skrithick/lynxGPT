from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from jobs.adapters import detect, smartrecruiters
from jobs.adapters._board import DetailBudget, detail_budget
from jobs.http import open_http
from jobs.settings import JobSettings
from lynxlib.fetch import AsyncFetcher, FetchError

FIX = Path(__file__).parent / "fixtures"
LIST = json.loads((FIX / "sr_bosch_list.json").read_text("utf-8"))
DETAIL = json.loads((FIX / "sr_bosch_detail.json").read_text("utf-8"))
BOARD = {"company": "BoschGroup"}
FIRST = LIST["content"][0]["id"]


class Server:
    def __init__(self, items: list[Any], detail_status: int = 200) -> None:
        self.items, self.detail_status = items, detail_status
        self.calls: list[httpx.Request] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.calls.append(req)
        if req.url.path.endswith("/postings"):
            start, size = int(req.url.params["offset"]), int(req.url.params["limit"])
            page = self.items[start : start + size]
            return httpx.Response(200, json={"content": page, "totalFound": len(self.items)})
        return httpx.Response(self.detail_status, json=DETAIL)

    def client(self) -> AsyncFetcher:
        async def nosleep(_: float) -> None: ...

        return open_http(JobSettings(), transport=httpx.MockTransport(self), sleep=nosleep)


@pytest.mark.parametrize(
    "url",
    [
        "https://careers.smartrecruiters.com/BoschGroup",
        "https://jobs.smartrecruiters.com/BoschGroup/744000-engineer",
        "https://api.smartrecruiters.com/v1/companies/BoschGroup/postings",
    ],
)
def test_match(url: str) -> None:
    assert detect(url) == ("smartrecruiters", BOARD)


async def test_record_and_description() -> None:
    srv = Server(LIST["content"])
    res = await smartrecruiters.fetch(BOARD, srv.client(), frozenset())
    assert res.complete and len(res.records) == 5
    rec = res.records[0]
    assert rec["url"] == f"https://jobs.smartrecruiters.com/BoschGroup/{FIRST}"
    assert (rec["job_type"], rec["company"]) == ("Full-time", "Bosch Group")
    assert "<h3>" in rec["description"]
    assert all(c.url.params["country"] == "in" for c in srv.calls if "offset" in c.url.params)


async def test_paging_known_and_probe() -> None:
    items = [{**LIST["content"][0], "id": str(i)} for i in range(150)]
    srv = Server(items)
    res = await smartrecruiters.fetch(BOARD, srv.client(), {str(i) for i in range(150)})
    assert len(res.records) == 150 and len(srv.calls) == 2
    assert "description" not in res.records[0]
    probe = Server(items)
    assert await smartrecruiters.probe(BOARD, probe.client()) == 150
    assert probe.calls[0].url.params["limit"] == "1"


async def test_detail_failures() -> None:
    gone = await smartrecruiters.fetch(BOARD, Server(LIST["content"], 404).client(), frozenset())
    assert len(gone.records) == 5 and "description" not in gone.records[0]
    refused = await smartrecruiters.fetch(BOARD, Server(LIST["content"], 403).client(), frozenset())
    assert len(refused.records) == 5 and "description" not in refused.records[0]


async def test_wrong_shape_raises() -> None:
    srv = Server([])
    assert (await smartrecruiters.fetch(BOARD, srv.client(), frozenset())).records == []
    client = open_http(
        JobSettings(), transport=httpx.MockTransport(lambda _: httpx.Response(200, json={}))
    )
    with pytest.raises(FetchError):
        await smartrecruiters.probe(BOARD, client)


async def test_postings_too_old_to_keep_are_not_opened() -> None:
    old = {**LIST["content"][0], "id": "old", "releasedDate": "2017-08-30T10:00:00.000Z"}
    new = {**LIST["content"][0], "id": "new", "releasedDate": "2026-12-01T10:00:00.000Z"}
    srv = Server([old, new])
    oldest = datetime(2026, 1, 1, tzinfo=UTC)
    token = detail_budget.set(DetailBudget(asyncio.get_running_loop().time() + 60, oldest=oldest))
    try:
        res = await smartrecruiters.fetch(BOARD, srv.client(), frozenset())
    finally:
        detail_budget.reset(token)
    assert [("description" in r) for r in res.records] == [False, True]
    assert len(srv.calls) == 2  # the list and the new job
