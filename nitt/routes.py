"""The app's routes. Bodies have the earlier backend's names and shapes."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from lynxlib.core.errors import (
    LLM_UNAVAILABLE,
    ConfigError,
    LLMDisabledError,
    NotFound,
    ServiceUnavailable,
)
from lynxlib.core.log import get_logger
from lynxlib.db import Base
from lynxlib.documents.text import storable
from lynxlib.retrieval import Turn as EarlierTurn
from lynxlib.retrieval.history import HISTORY_TURNS
from lynxlib.web.guards import require_admin_token
from nitt import models, operations
from nitt.answers import NEWEST_NOTICES, build_answerer
from nitt.app import Nitt
from nitt.ingest import IngestSummary, SiteIngestSummary

log = get_logger("nitt.routes")

UNAVAILABLE = "This is unavailable at the moment; try again later"
QUESTION_CHARS = 1_000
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


class QueryRequest(BaseModel):
    question: str = Field(min_length=1, max_length=QUESTION_CHARS)
    history: list[Turn] = []  # earlier turns of this chat, oldest first; only the last few are used

    @field_validator("question", mode="before")
    @classmethod
    def _encodable(cls, value: object) -> object:
        # Before the length check, which refuses a lone surrogate as not being text.
        return storable(value) if isinstance(value, str) else value

    @field_validator("history", mode="before")
    @classmethod
    def _last_turns(cls, value: object) -> object:
        """The turns that are read, so that no earlier one can fail the request."""
        if value is None:
            return []
        if not isinstance(value, list):
            return value
        return [turn if isinstance(turn, dict) else {} for turn in value[-HISTORY_TURNS:]]


class Source(BaseModel):
    type: str  # "notice" or "page"
    title: str
    url: str | None = None


class QueryResponse(BaseModel):
    answer: str
    sources: list[Source]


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


async def _for_anyone(request: Request) -> AsyncIterator[None]:
    """For the open routes: what an error says about the server's setup stays in the log."""
    try:
        yield
    except (ConfigError, LLMDisabledError) as exc:
        log.error(
            "api.not_set_up",
            "A request could not be served",
            path=request.url.path,
            reason=exc.message,
        )
        message = LLM_UNAVAILABLE if isinstance(exc, LLMDisabledError) else UNAVAILABLE
        raise ServiceUnavailable(message, code=exc.code) from exc


def router(nitt: Nitt) -> APIRouter:
    """The routes of one `Nitt`, to be mounted under a prefix."""
    anyone = APIRouter(dependencies=[Depends(_for_anyone)])
    admin = APIRouter(dependencies=[Depends(require_admin_token)])
    answerer = build_answerer(nitt)
    db = nitt.deps.db

    async def find[T: Base](table: type[T], item_id: int, missing: str) -> T:
        row = None
        if 0 < item_id < 2**31:  # the database refuses to even compare a larger number
            async with db.read() as s:
                row = await s.get(table, item_id)
        if row is None:
            raise NotFound(missing)
        return row

    @anyone.post("/query", response_model=QueryResponse)
    async def query(body: QueryRequest) -> QueryResponse:
        history = [
            EarlierTurn(t.question, t.answer) for t in body.history if t.question or t.answer
        ]
        answer = await answerer.ask(body.question, history)
        sources = [
            Source(type=_SOURCE_TYPES[c.source], title=c.title, url=c.url) for c in answer.sources
        ]
        return QueryResponse(answer=answer.text, sources=sources)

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
