"""The app's routes. Bodies have the earlier backend's names and shapes."""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from lynxlib.core.errors import (
    LLM_UNAVAILABLE,
    ConfigError,
    LLMDisabledError,
    LynxError,
    NotFound,
    TooManyRequests,
)
from lynxlib.core.log import get_logger
from lynxlib.crawl import CrawlError
from lynxlib.db import Base
from lynxlib.documents.text import storable
from lynxlib.fetch import FetchError
from lynxlib.retrieval import Answer
from lynxlib.retrieval import Turn as EarlierTurn
from lynxlib.web.events import Event, event_stream
from lynxlib.web.guards import client_ip, enforce, limited_body, require_admin_token
from nitt import models, operations
from nitt.answers import CHAT_TURNS, NEWEST_NOTICES, build_answerer
from nitt.app import Nitt
from nitt.ingest import IngestSummary, SiteIngestSummary

log = get_logger("nitt.routes")

UNAVAILABLE = "This is unavailable at the moment; try again later"
SITE_UNREADABLE = "The institute's site could not be read"
CRAWL_FAILED = "The crawl failed; see the server's log"
DAY_USED_UP = "Today's limit on questions is reached; try again tomorrow"
QUESTION_CHARS = 1_000
SUMMARY_CHARS = 1_500
SUMMARY_TURNS = 8  # summed up at once
BODY_BYTES = 1_048_576  # far more than a question with a long chat needs
_SOURCE_TYPES = {"notices": "notice", "site_pages": "page"}


class Turn(BaseModel):
    """An earlier turn. One that is odd or incomplete is read as far as it goes."""

    question: str = ""
    answer: str = ""

    @field_validator("question", "answer", mode="before")
    @classmethod
    def _text(cls, value: object) -> str:
        return storable(value) if isinstance(value, str) else ""

    @field_validator("question")
    @classmethod
    def _as_long_as_a_question(cls, value: str) -> str:
        # The library shortens answers only; a huge question would not fit the chat budget.
        return value[:QUESTION_CHARS]


def _turns(value: object, most: int) -> object:
    """The turns that are read, so that no earlier one can fail the request."""
    if value is None:
        return []
    if not isinstance(value, list):
        return value
    return [turn if isinstance(turn, dict) else {} for turn in value[-most:]]


def _summary(value: object) -> str:
    return storable(value)[:SUMMARY_CHARS] if isinstance(value, str) else ""


class QueryRequest(BaseModel):
    question: str = Field(min_length=1, max_length=QUESTION_CHARS)
    history: list[Turn] = []  # earlier turns of this chat, oldest first; only the last few are used
    summary: str = ""  # of the turns before those, as `/query/summary` gave it

    @field_validator("question", mode="before")
    @classmethod
    def _encodable(cls, value: object) -> object:
        # Before the length check, which refuses a lone surrogate as not being text.
        return storable(value) if isinstance(value, str) else value

    @field_validator("history", mode="before")
    @classmethod
    def _last_turns(cls, value: object) -> object:
        return _turns(value, CHAT_TURNS)

    @field_validator("summary", mode="before")
    @classmethod
    def _short(cls, value: object) -> str:
        return _summary(value)


class SummaryRequest(BaseModel):
    history: list[Turn] = Field(min_length=1)  # the turns to sum up, oldest first
    summary: str = ""  # of the turns before them

    @field_validator("history", mode="before")
    @classmethod
    def _last_turns(cls, value: object) -> object:
        return _turns(value, SUMMARY_TURNS)

    @field_validator("summary", mode="before")
    @classmethod
    def _short(cls, value: object) -> str:
        return _summary(value)


class SummaryResponse(BaseModel):
    summary: str


class Source(BaseModel):
    type: str  # "notice" or "page"
    title: str
    url: str | None = None


class QueryResponse(BaseModel):
    answer: str
    sources: list[Source]


def _earlier(body: QueryRequest | SummaryRequest) -> list[EarlierTurn]:
    return [EarlierTurn(t.question, t.answer) for t in body.history if t.question or t.answer]


def _reply(answer: Answer) -> QueryResponse:
    sources = [
        Source(type=_SOURCE_TYPES[c.source], title=c.title, url=c.url) for c in answer.sources
    ]
    return QueryResponse(answer=answer.text, sources=sources)


class _Row(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class Notice(_Row):
    id: int
    canonical_url: str
    title: str
    published_at: datetime | None
    current_hash: str
    version_count: int
    first_seen_at: datetime
    last_checked_at: datetime


class NoticeVersion(_Row):
    id: int
    notice_id: int
    version_no: int
    content_hash: str
    raw_snapshot_key: str
    text: str
    created_at: datetime


class NoticeDetail(_Row):
    notice: Notice
    versions: list[NoticeVersion]


class SitePage(_Row):
    id: int
    url: str
    title: str | None
    content_type: str
    snapshot_key: str
    content_hash: str
    last_scraped_at: datetime


def _withheld(request: Request, exc: LynxError, message: str) -> LynxError:
    """`exc` as the caller gets it: its code and status, with `message`. Its own is only logged."""
    log.error(
        "api.error_withheld",
        "An error's detail was kept from the caller",
        path=request.url.path,
        code=exc.code,
        reason=exc.message,
    )
    error = LynxError(message, code=exc.code)
    error.http_status = exc.http_status
    return error


async def _for_anyone(request: Request) -> AsyncIterator[None]:
    """For the open routes: what an error says about the server's setup stays in the log."""
    try:
        yield
    except (ConfigError, LLMDisabledError) as exc:
        message = LLM_UNAVAILABLE if isinstance(exc, LLMDisabledError) else UNAVAILABLE
        raise _withheld(request, exc, message) from exc


async def _for_admin(request: Request) -> AsyncIterator[None]:
    """For the admin's routes: what the site, the network or the crawl's process said stays in
    the log. Errors in this server's own words, such as a missing setting, are passed on."""
    try:
        yield
    except (FetchError, CrawlError) as exc:
        message = CRAWL_FAILED if isinstance(exc, CrawlError) else SITE_UNREADABLE
        raise _withheld(request, exc, message) from exc


def router(nitt: Nitt) -> APIRouter:
    """The routes of one `Nitt`, to be mounted under a prefix."""
    anyone = APIRouter(dependencies=[Depends(_for_anyone)], route_class=limited_body(BODY_BYTES))
    # In this order: a refused caller gets no further than the token.
    admin = APIRouter(dependencies=[Depends(require_admin_token), Depends(_for_admin)])
    answerer = build_answerer(nitt)
    db = nitt.deps.db

    async def allow(request: Request, what: str) -> None:
        """Count a model call against the caller's limit for `what`, then against everybody's
        for the day."""
        limits, deps = nitt.settings, nitt.deps
        ip = client_ip(request, deps)
        # The caller's own first: one who is over it must not use up the others' day.
        await enforce(deps, what, ip, limits.nitt_questions_per_minute, 60)
        try:
            await enforce(deps, "nitt_day", "all", limits.nitt_questions_per_day, 86_400)
        except TooManyRequests as exc:
            log.warning("nitt.day_used_up", "The day's limit on questions is reached")
            raise TooManyRequests(DAY_USED_UP, retry_after=exc.retry_after) from exc

    async def find[T: Base](table: type[T], item_id: int, missing: str) -> T:
        row = None
        if 0 < item_id < 2**31:  # the database refuses to even compare a larger number
            async with db.read() as s:
                row = await s.get(table, item_id)
        if row is None:
            raise NotFound(missing)
        return row

    @anyone.post("/query", response_model=QueryResponse)
    async def query(body: QueryRequest, request: Request) -> QueryResponse:
        await allow(request, "nitt_question")
        return _reply(await answerer.ask(body.question, _earlier(body), summary=body.summary))

    @anyone.post("/query/stream", response_class=StreamingResponse)
    async def query_stream(body: QueryRequest, request: Request) -> StreamingResponse:
        """Server-sent events: `text` for each piece as it is written, `{"text"}`, then `answer`,
        the body of `/query`, which replaces them. If it breaks off, `error` comes last."""
        await allow(request, "nitt_question")
        written = answerer.stream(body.question, _earlier(body), summary=body.summary)

        async def events() -> AsyncGenerator[Event]:
            async with aclosing(written) as pieces:
                async for piece in pieces:
                    if isinstance(piece, str):
                        yield "text", {"text": piece}
                    else:
                        yield "answer", _reply(piece).model_dump()

        return await event_stream(events())

    @anyone.post("/query/summary", response_model=SummaryResponse)
    async def query_summary(body: SummaryRequest, request: Request) -> SummaryResponse:
        """The older turns of a chat in a few lines, for the page to keep and send with its next
        questions. Nothing of it is stored."""
        await allow(request, "nitt_summary")
        text = await answerer.summarize(_earlier(body), summary=body.summary)
        return SummaryResponse(summary=text[:SUMMARY_CHARS])

    @anyone.get("/notices", response_model=list[Notice])
    async def notices() -> Any:
        async with db.read() as s:
            return list(await s.scalars(select(models.Notice).order_by(*NEWEST_NOTICES)))

    @anyone.get("/notices/{notice_id}", response_model=NoticeDetail)
    async def notice(notice_id: int) -> Any:
        found = await find(models.Notice, notice_id, "Notice not found")
        versions = (
            select(models.NoticeVersion)
            .where(models.NoticeVersion.notice_id == notice_id)
            .order_by(models.NoticeVersion.version_no)
        )
        async with db.read() as s:
            return {"notice": found, "versions": list(await s.scalars(versions))}

    @anyone.get("/pages", response_model=list[SitePage])
    async def pages() -> Any:
        # An ingest dates every page it saw, so pages of one run tie: the later added one first.
        newest = (models.SitePage.last_scraped_at.desc(), models.SitePage.id.desc())
        async with db.read() as s:
            return list(await s.scalars(select(models.SitePage).order_by(*newest)))

    @anyone.get("/pages/{page_id}", response_model=SitePage)
    async def page(page_id: int) -> Any:
        return await find(models.SitePage, page_id, "Page not found")

    @admin.post("/ingest")
    async def ingest() -> IngestSummary:
        return await operations.update_notices(nitt)

    @admin.post("/ingest/site")
    async def ingest_site() -> SiteIngestSummary:
        return await operations.update_site(nitt)

    @admin.post("/crawl")
    async def crawl() -> operations.CrawlSummary:
        return await operations.crawl(nitt)

    @admin.post("/flush")
    async def flush() -> operations.FlushSummary:
        return await operations.flush(nitt)

    routes = APIRouter(tags=["nitt"])
    routes.include_router(anyone)
    routes.include_router(admin)
    return routes
