"""The inbox routes: what is new for the signed-in user, and marking it as read."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from lynxlib.accounts.guards import CurrentUser
from lynxlib.alerts.inbox import Inbox, InboxSource
from lynxlib.deps import Deps
from lynxlib.web.guards import DepsDep, limited_body

BODY_BYTES = 8192


class EntryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    source: str
    id: str
    title: str
    detail: str
    at: AwareDatetime
    read: bool


class ListingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    items: list[EntryOut]
    unread: int
    missing: list[str]


class Read(BaseModel):
    source: str
    id: str = Field(min_length=1, max_length=200, pattern=r"^[\w.:-]+$")


class ReadAll(BaseModel):
    up_to: dict[str, AwareDatetime]


def router(sources: Mapping[str, InboxSource]) -> APIRouter:
    """The routes, for a server to mount once for all its apps. `sources` are the apps' own."""
    routes = APIRouter(tags=["inbox"], route_class=limited_body(BODY_BYTES))

    def inbox_of(deps: Deps) -> Inbox:
        return Inbox(deps.db, deps.clock, sources)

    @routes.get("", response_model=ListingOut)
    async def list_items(deps: DepsDep, user: CurrentUser) -> Any:
        return await inbox_of(deps).list(user.id)

    @routes.post("/read", status_code=204)
    async def read(body: Read, deps: DepsDep, user: CurrentUser) -> None:
        await inbox_of(deps).mark_read(user.id, body.source, body.id)

    @routes.post("/read-all", status_code=204)
    async def read_all(body: ReadAll, deps: DepsDep, user: CurrentUser) -> None:
        await inbox_of(deps).mark_all_read(user.id, body.up_to)

    return routes
