"""Answers that a browser may keep."""

from __future__ import annotations

from typing import Any

import httpx
from fastapi import APIRouter, FastAPI, Request, Response
from pydantic import BaseModel

from lynxlib.web.replies import versioned_json


class Item(BaseModel):
    name: str


def _client(version: list[str], made: list[int]) -> httpx.AsyncClient:
    routes = APIRouter()

    @routes.get("/item", response_model=Item)
    def item(request: Request) -> Response:
        def make() -> dict[str, Any]:
            made.append(1)
            return {"name": "₹ é"}

        return versioned_json(request, version[0], make, max_age_s=30)

    app = FastAPI()
    app.include_router(routes)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_an_unchanged_answer_is_neither_made_nor_sent_again() -> None:
    version, made = ["a-1"], list[int]()
    async with _client(version, made) as client:
        first = await client.get("/item")
        assert first.content == '{"name":"₹ é"}'.encode()
        assert first.headers["content-type"] == "application/json"
        known = {"If-None-Match": first.headers["etag"]}
        same = await client.get("/item", headers=known)
        assert (same.status_code, same.content, len(made)) == (304, b"", 1)
        for reply in (first, same):
            assert reply.headers["etag"] == 'W/"a-1"'
            assert reply.headers["cache-control"] == "private, max-age=30"
            assert reply.headers["vary"] == "Authorization"
        version[0] = "a-2"
        changed = await client.get("/item", headers=known)
        assert (changed.status_code, changed.headers["etag"], len(made)) == (200, 'W/"a-2"', 2)
