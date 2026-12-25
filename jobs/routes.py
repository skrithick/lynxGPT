"""The app's routes, as docs/jobs-api.md describes them."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from jobs import claude_queue, operations, query
from jobs.app import Jobs
from lynxlib.accounts.guards import CurrentUser, current_user
from lynxlib.search import local
from lynxlib.web.guards import limited_body, require_admin_token
from lynxlib.web.replies import versioned_json

BODY_BYTES = 262_144  # a thousand slugs, with room to spare
MAX_AGE_S = 30
_STARTED = f"{int(time.time()):x}"  # a new release may answer differently from the same index


class Job(BaseModel):
    id: str
    title: str
    company: str
    location: str | None
    job_type: str | None
    salary_text: str | None
    salary_min: int | float | None
    salary_max: int | float | None
    salary_currency: str | None
    salary_period: str | None
    posted_at: str | None  # midnight of the day
    posted_or_older: bool  # the site only says "30+ days ago"
    remote: bool
    country: str
    url: str
    first_seen_at: str
    is_active: bool
    site: str
    cities: list[str]
    work_mode: str | None
    category: str | None
    experience_min: int | float | None
    experience_max: int | float | None
    skills: list[str]
    summary: str | None
    fresher: bool
    closes_on: str | None  # the last day to apply
    industry: str | None


class JobPage(BaseModel):
    items: list[Job]
    total: int
    limit: int
    offset: int
    took_ms: float
    corrected: str | None
    facets: dict[str, list[tuple[str, int]]] | None  # on the first page only


class JobChange(BaseModel):
    id: int
    kind: str
    reactivated: bool
    diff: dict[str, Any]
    created_at: datetime


class JobDetail(Job):
    description: str | None  # Markdown
    education: str | None
    degree: str | None
    branches: list[str]
    benefits: list[str]
    shift: str | None
    travel: bool | None
    relocation: bool | None
    cgpa_min: float | None
    marks_min: float | None
    grad_years: list[int]
    walk_in: bool | None
    women: bool | None
    key_duties: list[str]  # the short version of the description; may be empty
    key_needs: list[str]
    experience_level: str | None
    changes: list[JobChange]
    similar: list[Job]


class Suggestion(BaseModel):
    kind: str
    text: str


class Suggestions(BaseModel):
    suggestions: list[Suggestion]


class Stats(BaseModel):
    jobs: int
    companies: int
    added_today: int
    synced_at: str | None


class Change(JobChange):
    job_id: str
    title: str
    company: str
    url: str
    site: str


class Site(BaseModel):
    id: int
    slug: str
    name: str
    url: str
    status: str
    browser_mode: str
    interval_hours: int
    last_good_count: int | None
    last_run_at: datetime | None
    next_run_at: datetime | None
    active_jobs: int
    needs_review: bool


class Scraper(BaseModel):
    id: int
    site: str
    version: int
    status: str
    strategy: str
    origin: str
    created_at: datetime
    last_run_status: str | None
    last_run_at: datetime | None


class TrackerIn(BaseModel):
    """What is left out keeps its value in a change."""

    model_config = ConfigDict(extra="forbid")
    company: str | None = None
    role_keywords: list[str] | None = None
    location: str | None = None
    job_type: str | None = None
    experience_level: str | None = None
    skills: list[str] | None = None
    min_salary: int | None = Field(None, ge=0)
    remote: bool | None = None
    active: bool | None = None
    email_enabled: bool | None = None
    inapp_enabled: bool | None = None


class Tracker(BaseModel):
    id: int
    company: str | None
    role_keywords: list[str]
    location: str | None
    job_type: str | None
    experience_level: str | None
    skills: list[str]
    min_salary: int | None
    remote: bool | None
    active: bool
    email_enabled: bool
    inapp_enabled: bool
    created_at: datetime


class Digest(BaseModel):
    status: str
    job_count: int
    created_at: datetime


class NotificationStatus(BaseModel):
    enrolled: bool
    watermark: datetime | None
    next_digest_at: datetime | None
    last_digest: Digest | None
    email_enabled: bool


class FailedSite(BaseModel):
    slug: str
    company: str
    url: str
    state: str
    reason: str | None
    fail_streak: int
    last_run_at: datetime | None
    note: str | None


class FailedSites(BaseModel):
    items: list[FailedSite]
    total: int
    counts: dict[str, int]


Slugs = Annotated[list[str], Field(min_length=1, max_length=1000)]


class Send(BaseModel):
    slugs: Slugs | None = None
    all: bool = False

    @model_validator(mode="after")
    def _one_choice(self) -> Send:
        if self.all == (self.slugs is not None):
            raise ValueError("give either slugs or all")
        return self


class Dismiss(BaseModel):
    slugs: Slugs


class Approved(BaseModel):
    approved: int


class Dismissed(BaseModel):
    dismissed: int


_FILTER_PARAMETERS = [
    {"name": name, "in": "query", "description": schema["description"], "schema": schema}
    for name, schema in query.FILTERS.json_schema()["properties"].items()
]


def router(jobs: Jobs) -> APIRouter:
    @asynccontextmanager
    async def lifespan(_: Any) -> AsyncIterator[None]:
        async with operations.serve(jobs):
            yield

    api = APIRouter(tags=["jobs"], lifespan=lifespan)
    signed_in = [Depends(current_user)]

    def versioned(request: Request, make: Any) -> Response:
        version = f"{_STARTED}-{jobs.index.version}"
        return versioned_json(request, version, make, max_age_s=MAX_AGE_S)

    # Search is in plain functions: FastAPI runs them in threads, so SQLite never holds up the
    # event loop.
    @api.get(
        "",
        dependencies=signed_in,
        response_model=JobPage,
        openapi_extra={"parameters": _FILTER_PARAMETERS},
    )
    def list_jobs(
        request: Request,
        q: Annotated[str, Query(max_length=200)] = "",
        sort: Literal["relevance", "newest", "salary"] = "relevance",
        limit: Annotated[int | None, Query(ge=1)] = None,
        offset: Annotated[int, Query(ge=0, le=10_000)] = 0,
    ) -> Response:
        filters = query.FILTERS.from_query(request.query_params.getlist)
        return versioned(
            request,
            lambda: asdict(
                operations.search(jobs, q, filters, sort=sort, limit=limit, offset=offset)
            ),
        )

    api.include_router(_user_routes(jobs, versioned), dependencies=signed_in)
    api.include_router(_admin_routes(jobs), prefix="/admin")
    return api


def _user_routes(jobs: Jobs, versioned: Any) -> APIRouter:
    db = jobs.deps.db
    api = APIRouter(route_class=limited_body(BODY_BYTES))

    @api.get("/suggest", response_model=Suggestions)
    def suggest(request: Request, q: Annotated[str, Query(max_length=200)] = "") -> Response:
        reply: Response = versioned(request, lambda: {"suggestions": local.suggest(jobs.index, q)})
        return reply

    @api.get("/stats", response_model=Stats)
    def stats() -> dict[str, Any]:
        return query.stats(jobs.index)

    @api.get("/changes", response_model=list[Change])
    async def changes(
        kind: Literal["added", "updated", "removed"] | None = None,
        site: Annotated[str | None, Query(max_length=200, pattern=r"^[\w.-]+$")] = None,
        since: datetime | None = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> list[dict[str, Any]]:
        return await operations.changes(db, kind=kind, site=site, since=since, limit=limit)

    @api.get("/sites", response_model=list[Site])
    async def sites() -> list[dict[str, Any]]:
        return await operations.list_sites(db)

    @api.get("/scrapers", response_model=list[Scraper])
    async def scrapers() -> list[dict[str, Any]]:
        return await operations.list_scrapers(db)

    @api.get("/trackers", response_model=list[Tracker])
    async def trackers(user: CurrentUser) -> list[dict[str, Any]]:
        return await operations.list_trackers(jobs, user.id)

    @api.post("/trackers", status_code=201, response_model=Tracker)
    async def create_tracker(body: TrackerIn, user: CurrentUser) -> dict[str, Any]:
        return await operations.create_tracker(jobs, user.id, body.model_dump(exclude_unset=True))

    @api.patch("/trackers/{tracker_id}", response_model=Tracker)
    async def update_tracker(tracker_id: int, body: TrackerIn, user: CurrentUser) -> dict[str, Any]:
        given = body.model_dump(exclude_unset=True)
        return await operations.update_tracker(jobs, user.id, tracker_id, given)

    @api.delete("/trackers/{tracker_id}", status_code=204)
    async def delete_tracker(tracker_id: int, user: CurrentUser) -> None:
        await operations.delete_tracker(jobs, user.id, tracker_id)

    @api.get("/notifications/status", response_model=NotificationStatus)
    async def notifications(user: CurrentUser) -> dict[str, Any]:
        return await operations.notifications(jobs, user.id)

    # Last, because it matches any single word.
    @api.get("/{job_id}", response_model=JobDetail)
    async def job_detail(job_id: str) -> dict[str, Any]:
        return await operations.get_job(jobs, job_id)

    return api


def _admin_routes(jobs: Jobs) -> APIRouter:
    """Which failed sites are sent to Claude. The worker does the sending."""
    db, clock = jobs.deps.db, jobs.deps.clock
    api = APIRouter(
        dependencies=[Depends(require_admin_token)], route_class=limited_body(BODY_BYTES)
    )

    @api.get("/sites", response_model=FailedSites)
    async def failed_sites(
        state: Literal["waiting", "approved", "failed", "done"] = "waiting",
    ) -> dict[str, Any]:
        return await claude_queue.list_sites(db, state)

    @api.post("/sites/claude")
    async def send(body: Send) -> Approved:
        count = await claude_queue.approve(db, None if body.all else body.slugs, clock)
        return Approved(approved=count)

    @api.post("/sites/dismiss")
    async def dismiss(body: Dismiss) -> Dismissed:
        return Dismissed(dismissed=await claude_queue.dismiss(db, body.slugs, clock))

    return api
