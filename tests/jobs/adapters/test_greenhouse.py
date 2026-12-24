from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from jobs.adapters import detect, greenhouse
from jobs.http import open_http
from jobs.settings import JobSettings
from lynxlib.fetch import AsyncFetcher, FetchError, HttpError

DATA = json.loads((Path(__file__).parent / "fixtures/gh_databricks.json").read_text("utf-8"))
BOARD = {"token": "databricks"}


def client(handler: Callable[[httpx.Request], httpx.Response]) -> AsyncFetcher:
    async def nosleep(_: float) -> None: ...

    return open_http(JobSettings(), transport=httpx.MockTransport(handler), sleep=nosleep)


def serve(data: Any) -> AsyncFetcher:
    return client(lambda _: httpx.Response(200, json=data))


@pytest.mark.parametrize(
    "url",
    [
        "https://boards.greenhouse.io/databricks",
        "https://job-boards.greenhouse.io/databricks/jobs/123",
        "https://job-boards.eu.greenhouse.io/databricks",
        "https://boards.eu.greenhouse.io/embed/job_app?for=databricks&token=42",
        "https://boards.greenhouse.io/embed/job_board/js?for=databricks",
        "https://boards-api.greenhouse.io/v1/boards/databricks/jobs?content=true",
    ],
)
def test_match(url: str) -> None:
    assert detect(url) == ("greenhouse", BOARD)


async def test_india_only_and_original_html() -> None:
    res = await greenhouse.fetch(BOARD, serve(DATA), frozenset())
    assert res.complete and len(res.records) == 4
    first = res.records[0]
    assert first["ats_id"] == "6918763002"
    assert first["location"].startswith("Bengaluru, India; Mumbai, India")
    assert "<p" in first["description"] and "&lt;" not in first["description"][:200]
    assert await greenhouse.probe(BOARD, serve(DATA)) == 4


async def test_known_and_malformed() -> None:
    data = {"jobs": ["junk", {"id": 1}, *DATA["jobs"]]}
    res = await greenhouse.fetch(BOARD, serve(data), {"6918763002"})
    assert len(res.records) == 4 and "description" not in res.records[0]


async def test_failures_raise() -> None:
    with pytest.raises(FetchError):
        await greenhouse.fetch(BOARD, serve({"error": "moved"}), frozenset())
    with pytest.raises(HttpError):
        await greenhouse.fetch(BOARD, client(lambda _: httpx.Response(404)), frozenset())
