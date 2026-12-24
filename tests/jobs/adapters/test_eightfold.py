from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from jobs.adapters import detect, eightfold
from jobs.http import open_http
from jobs.settings import JobSettings
from lynxlib.fetch import AsyncFetcher, FetchError

FIX = Path(__file__).parent / "fixtures"
LIST = json.loads((FIX / "eightfold_qualcomm_list.json").read_text("utf-8"))
DETAIL = json.loads((FIX / "eightfold_qualcomm_detail.json").read_text("utf-8"))
BOARD = {"host": "qualcomm.eightfold.ai", "domain": "qualcomm.com"}
POSITIONS = LIST["data"]["positions"]


def client(handler: Any) -> AsyncFetcher:
    async def nosleep(_: float) -> None: ...

    return open_http(JobSettings(), transport=httpx.MockTransport(handler), sleep=nosleep)


def server(req: httpx.Request) -> httpx.Response:
    if req.url.path == "/careers":
        return httpx.Response(200, text="{&#34;domain&#34;: &#34;qualcomm.com&#34;}")
    assert req.url.params["domain"] == "qualcomm.com"
    if req.url.path.endswith("/search"):
        start = int(req.url.params["start"])
        data = {"count": len(POSITIONS), "positions": POSITIONS[start : start + 10]}
        return httpx.Response(200, json={"data": data})
    return httpx.Response(200, json=DETAIL)


def test_match() -> None:
    url = "https://qualcomm.eightfold.ai/careers/job/1?domain=qualcomm.com"
    assert detect(url) == ("eightfold", BOARD)
    assert eightfold.match("https://www.eightfold.ai/") is None


async def test_record_with_domain_from_page() -> None:
    known = {str(POSITIONS[1]["id"])}
    res = await eightfold.fetch({"host": BOARD["host"]}, client(server), known)
    assert res.complete and len(res.records) == 10
    first = res.records[0]
    assert first["url"] == "https://qualcomm.eightfold.ai/careers/job/446720545010"
    assert first["description"].startswith(DETAIL["data"]["jobDescription"])
    assert "description" not in res.records[1]
    assert await eightfold.probe(BOARD, client(server)) == len(POSITIONS)


async def test_wrong_shape_raises() -> None:
    with pytest.raises(FetchError):
        await eightfold.fetch(
            BOARD, client(lambda _: httpx.Response(200, json={"data": {}})), frozenset()
        )
