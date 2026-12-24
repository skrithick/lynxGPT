from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from jobs.adapters import detect, phenom
from jobs.http import open_http
from jobs.settings import JobSettings
from lynxlib.documents import to_blocks
from lynxlib.fetch import AsyncFetcher, FetchError

BOARD = {"base": "https://careers.x.com/global/en"}
JOB = {
    "jobId": "P-1",
    "title": "Engineer",
    "multi_location": ["Pune, India", "Austin, United States"],
    "type": "Permanent",
}
HTML = "<p><strong>Role</strong></p><ul><li>Build</li></ul>"


def page(ddo: Any) -> str:
    return f"<script>phApp.ddo = {json.dumps(ddo)};</script>"


def client(handler: Any) -> AsyncFetcher:
    async def nosleep(_: float) -> None: ...

    return open_http(JobSettings(), transport=httpx.MockTransport(handler), sleep=nosleep)


def server(detail: str, total: int = 1) -> Any:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/widgets":
            body = json.loads(req.content)
            assert body["selected_fields"] == {"country": ["India", "INDIA", "IND"]}
            assert (body["country"], body["lang"]) == ("global", "en_global")
            jobs = [JOB] if total else []
            result = {"totalHits": total, "data": {"jobs": jobs}}
            return httpx.Response(200, json={"refineSearch": result})
        return httpx.Response(200, text=detail)

    return handler


def test_match_only_when_unmistakable() -> None:
    assert detect("https://careers.x.com/global/en/search-results?from=10") == ("phenom", BOARD)
    assert phenom.match("https://careers.x.com/search-results") is None
    assert phenom.match("https://careers.x.com/global/en/job/P-1") is None


async def test_record_from_page_data() -> None:
    detail = page({"jobDetail": {"data": {"job": {"description": HTML}}}})
    res = await phenom.fetch(BOARD, client(server(detail)), frozenset())
    (rec,) = res.records
    assert rec["url"] == "https://careers.x.com/global/en/job/P-1"
    assert rec["location"] == "Pune, India; Austin, United States"
    assert to_blocks(rec["description"]) == "Role\n- Build"


async def test_json_ld_fallback_known_probe_and_empty() -> None:
    ld = json.dumps({"@type": "JobPosting", "description": HTML})
    detail = f'<html><script type="application/ld+json">{ld}</script></html>'
    res = await phenom.fetch(BOARD, client(server(detail)), frozenset())
    assert res.records[0]["description"] == HTML
    res = await phenom.fetch(BOARD, client(server(detail)), {"P-1"})
    assert "description" not in res.records[0]
    assert await phenom.probe(BOARD, client(server(detail, total=42))) == 42
    assert (await phenom.fetch(BOARD, client(server("", 0)), frozenset())).records == []


async def test_wrong_shape_raises() -> None:
    with pytest.raises(FetchError):
        await phenom.fetch(
            BOARD, client(lambda _: httpx.Response(200, json={"status": 1})), frozenset()
        )
