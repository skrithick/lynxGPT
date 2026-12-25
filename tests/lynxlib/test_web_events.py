"""Answers sent piece by piece, through the real app and its middleware."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from typing import Any

import httpx
import pytest
from fastapi import APIRouter
from fastapi.responses import StreamingResponse

from lynxlib.core.errors import LLM_UNAVAILABLE, LLMQuotaError, NotFound
from lynxlib.deps import Settings, build_deps
from lynxlib.web.app import create_app
from lynxlib.web.events import Event, event_stream

SECRET = "secret-key-123"


async def reply_of(*steps: Event | Exception, closed: list[str] | None = None) -> httpx.Response:
    router = APIRouter()

    async def events() -> AsyncGenerator[Event]:
        try:
            for step in steps:
                if isinstance(step, Exception):
                    raise step
                yield step
        finally:
            if closed is not None:
                closed.append("closed")

    @router.get("/pieces")
    async def pieces() -> StreamingResponse:
        return await event_stream(events())

    settings = Settings(_env_file=None, gzip_min_bytes=1)
    async with build_deps(settings, database_optional=True) as deps:
        app = create_app(deps, mounts=[("app", router)])
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get("/api/app/pieces")


def read(reply: httpx.Response) -> list[tuple[str, Any]]:
    found = []
    for event in reply.text.removesuffix("\n\n").split("\n\n"):
        name, data = event.split("\n")
        found.append((name.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    return found


async def test_events_arrive_as_sent_and_are_not_held_back() -> None:
    closed: list[str] = []
    sent: list[Event] = [("text", {"text": "a\n\nb \u20b9"}), ("answer", {"n": 1})]
    reply = await reply_of(*sent, closed=closed)
    assert (reply.status_code, read(reply), closed) == (200, sent, ["closed"])
    assert reply.headers["content-type"].startswith("text/event-stream")
    assert "content-encoding" not in reply.headers  # compressing would wait for more text
    assert (reply.headers["x-accel-buffering"], reply.headers["cache-control"]) == (
        "no",
        "no-store",
    )


async def test_a_failure_before_the_first_event_has_its_status() -> None:
    reply = await reply_of(NotFound("no such thing"))
    assert reply.status_code == 404
    assert reply.json() == {"error": {"code": "not_found", "message": "no such thing"}}


@pytest.mark.parametrize(
    ("failure", "code", "message"),
    [
        (LLMQuotaError(SECRET), "llm_quota", LLM_UNAVAILABLE),
        (NotFound("gone"), "not_found", "gone"),
        (RuntimeError(SECRET), "internal", "internal server error"),
    ],
)
async def test_a_later_failure_is_the_last_event(
    failure: Exception, code: str, message: str
) -> None:
    reply = await reply_of(("text", {"text": "a"}), failure)
    assert reply.status_code == 200
    assert read(reply)[1:] == [("error", {"code": code, "message": message})]
    assert SECRET not in reply.text
