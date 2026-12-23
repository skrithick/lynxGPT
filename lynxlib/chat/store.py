"""Chat persistence: sessions per user and their messages."""

from __future__ import annotations

import math
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import and_, case, delete, func, insert, literal, select, update

from lynxlib.chat.models import ChatMessage, ChatSession
from lynxlib.core.errors import NotFound
from lynxlib.db import Database
from lynxlib.documents.text import storable

TITLE_MAX = 60
DEFAULT_TITLE = "New chat"
_NOT_FOUND = "chat session not found"

_SESSION_COLS = (
    ChatSession.id,
    ChatSession.title,
    ChatSession.message_count,
    ChatSession.created_at,
    ChatSession.updated_at,
)


def storable_json(value: Any) -> Any:
    """JSON from a model or a tool, without what the database cannot hold."""
    if isinstance(value, str):
        return storable(value)
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {storable_json(k): storable_json(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [storable_json(v) for v in value]
    return value


async def create_session(db: Database, user_id: int, now: datetime) -> dict[str, Any]:
    sid = uuid.uuid4()
    async with db.session() as s, s.begin():
        await s.execute(
            insert(ChatSession).values(
                id=sid, user_id=user_id, title=DEFAULT_TITLE, created_at=now, updated_at=now
            )
        )
    return {
        "id": sid,
        "title": DEFAULT_TITLE,
        "message_count": 0,
        "created_at": now,
        "updated_at": now,
    }


async def list_sessions(db: Database, user_id: int) -> list[dict[str, Any]]:
    async with db.read() as s:
        res = await s.execute(
            select(*_SESSION_COLS)
            .where(ChatSession.user_id == user_id)
            .order_by(ChatSession.updated_at.desc(), ChatSession.id)
        )
        return [dict(r._mapping) for r in res]


async def require_session(db: Database, user_id: int, session_id: uuid.UUID) -> dict[str, Any]:
    """The session if it belongs to the user, else NotFound (never reveals other users')."""
    async with db.read() as s:
        row = (
            await s.execute(
                select(*_SESSION_COLS).where(
                    ChatSession.id == session_id, ChatSession.user_id == user_id
                )
            )
        ).first()
    if row is None:
        raise NotFound(_NOT_FOUND)
    return dict(row._mapping)


async def delete_session(db: Database, user_id: int, session_id: uuid.UUID) -> None:
    async with db.session() as s, s.begin():
        res = await s.execute(
            delete(ChatSession)
            .where(ChatSession.id == session_id, ChatSession.user_id == user_id)
            .returning(ChatSession.id)
        )
        if res.first() is None:
            raise NotFound(_NOT_FOUND)


async def list_messages(db: Database, session_id: uuid.UUID) -> list[dict[str, Any]]:
    """Every message, oldest first. Call `require_session` first: this does not check the owner."""
    async with db.read() as s:
        res = await s.execute(
            select(
                ChatMessage.id,
                ChatMessage.role,
                ChatMessage.content,
                ChatMessage.tool_events,
                ChatMessage.status,
                ChatMessage.created_at,
            )
            .where(ChatMessage.session_id == session_id)
            .order_by(ChatMessage.id)
        )
        return [dict(r._mapping) for r in res]


async def recent_messages(
    db: Database, session_id: uuid.UUID, max_chars: int, max_messages: int
) -> list[dict[str, Any]]:
    """The newest messages' `role` and `content`, oldest first: at most `max_messages`, and none
    that has more than `max_chars` characters of text after it."""
    length = func.length(ChatMessage.content)
    newer = func.sum(length).over(order_by=ChatMessage.id.desc()) - length
    newest = (
        select(ChatMessage.id, ChatMessage.role, ChatMessage.content, newer.label("newer"))
        .where(ChatMessage.session_id == session_id)
        .order_by(ChatMessage.id.desc())
        .limit(max_messages)
        .subquery()
    )
    async with db.read() as s:
        res = await s.execute(
            select(newest.c.role, newest.c.content)
            .where(newest.c.newer <= max_chars)
            .order_by(newest.c.id)
        )
        return [dict(r._mapping) for r in res]


async def append_message(
    db: Database,
    session_id: uuid.UUID,
    role: str,
    content: str,
    now: datetime,
    *,
    tool_events: list[Any] | None = None,
    status: str = "complete",
) -> int:
    """Insert a message and bump the session (count, updated_at, first-user title) at once.

    NotFound if there is no such session, say because it was deleted meanwhile.
    """
    content = storable(content)
    first_user = and_(literal(role) == "user", ChatSession.message_count == 0)
    session = (
        update(ChatSession)
        .where(ChatSession.id == session_id)
        .values(
            updated_at=now,
            message_count=ChatSession.message_count + 1,
            title=case(
                (first_user, func.left(literal(content), TITLE_MAX)), else_=ChatSession.title
            ),
        )
        .returning(ChatSession.id)
        .cte("s")
    )
    values = {
        "role": role,
        "content": content,
        "tool_events": storable_json(tool_events or []),
        "status": status,
        "created_at": now,
    }
    columns = ChatMessage.__table__.c
    # The message is made from the updated session's row, so without a session there is none.
    statement = (
        insert(ChatMessage)
        .from_select(
            ["session_id", *values],
            select(session.c.id, *(literal(v, columns[k].type) for k, v in values.items())),
        )
        .returning(ChatMessage.id)
    )
    async with db.session() as s, s.begin():
        new_id = await s.scalar(statement)
    if new_id is None:
        raise NotFound(_NOT_FOUND)
    return int(new_id)
