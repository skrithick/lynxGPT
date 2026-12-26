"""A person's inbox: what is new for them, from several sources, and which of it they have read.

Items are not stored: each source is asked for its newest when the inbox is opened. Only what a
person has read is kept. Mail is apart from it: a digest marks nothing as read, and reading
changes no digest.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from lynxlib.accounts.models import User
from lynxlib.alerts.digest import COMMIT_MARGIN
from lynxlib.alerts.local import LocalMatcher
from lynxlib.alerts.models import InboxMark, SavedSearch
from lynxlib.core.clock import Clock
from lynxlib.core.errors import LynxError, NotFound
from lynxlib.core.log import get_logger
from lynxlib.db import Database

log = get_logger("inbox")

KEEP = timedelta(days=30)  # older items are not shown
PER_SOURCE = 50  # the newest of each source, so that a busy one does not crowd out the others
IDS_KEPT = 500  # read one by one; more than can be on show, so only ids long gone are dropped


@dataclass(frozen=True)
class InboxItem:
    id: str
    title: str
    at: datetime  # when it became news, not a date of its own
    detail: str = ""


class InboxSource(Protocol):
    """Gives the newest items of (since, until], newest first, at most `limit`."""

    async def __call__(
        self, user_id: int, since: datetime, until: datetime, limit: int, /
    ) -> Sequence[InboxItem]: ...


@dataclass(frozen=True)
class Entry:
    source: str
    id: str
    title: str
    detail: str
    at: datetime
    read: bool


@dataclass(frozen=True)
class Listing:
    items: list[Entry]
    unread: int
    missing: list[str]  # sources that could not be asked just now


@dataclass(frozen=True)
class Inbox:
    """`db` holds the accounts. A source may read any database."""

    db: Database
    clock: Clock
    sources: Mapping[str, InboxSource]

    async def list(self, user_id: int) -> Listing:
        """The newest first. What came before the account was made counts as read."""
        async with self.db.read() as s:
            joined = await s.scalar(select(User.created_at).where(User.id == user_id))
            rows = await s.scalars(select(InboxMark).where(InboxMark.user_id == user_id))
            marks = {row.source: (row.read_to, frozenset(row.read_ids)) for row in rows}
        if joined is None:
            raise NotFound("no such user")
        now = self.clock.now()
        # Up to the margin only: an item committed late would lie before a time already read.
        found = await asyncio.gather(
            *(self._ask(name, user_id, now - KEEP, now - COMMIT_MARGIN) for name in self.sources)
        )
        entries = []
        for name, items in zip(self.sources, found, strict=True):
            read_to, ids = marks.get(name, (None, frozenset()))
            read_to = read_to or joined
            entries += [
                Entry(name, i.id, i.title, i.detail, i.at, i.at <= read_to or i.id in ids)
                for i in items or ()
            ]
        entries.sort(key=lambda e: e.at, reverse=True)
        return Listing(
            items=entries,
            unread=sum(not e.read for e in entries),
            missing=[n for n, items in zip(self.sources, found, strict=True) if items is None],
        )

    async def _ask(
        self, name: str, user_id: int, since: datetime, until: datetime
    ) -> Sequence[InboxItem] | None:
        try:
            return await self.sources[name](user_id, since, until, PER_SOURCE)
        except Exception as exc:  # one source's trouble must not hide the others
            log.warning(
                "inbox.source_failed",
                "A source of the inbox could not be read",
                source=name,
                reason=exc.message if isinstance(exc, LynxError) else type(exc).__name__,
            )
            return None

    async def mark_read(self, user_id: int, source: str, item_id: str) -> None:
        async with self.db.session() as s, s.begin():
            row = await self._mark(s, user_id, source)
            row.read_ids = [*(i for i in row.read_ids if i != item_id), item_id][-IDS_KEPT:]

    async def mark_all_read(self, user_id: int, up_to: Mapping[str, datetime]) -> None:
        """All of each source up to a time: that of the newest item the person was shown, so
        that what came since stays unread."""
        now = self.clock.now()
        async with self.db.session() as s, s.begin():
            for source, at in sorted(up_to.items()):  # in one order, or two calls could deadlock
                row = await self._mark(s, user_id, source)
                shown = min(at, now)
                row.read_to = max(row.read_to or shown, shown)

    async def _mark(self, s: AsyncSession, user_id: int, source: str) -> InboxMark:
        """The person's row for a source, made if need be, and locked."""
        if source not in self.sources:
            raise NotFound("no such source")
        key = {"user_id": user_id, "source": source}
        await s.execute(insert(InboxMark).values(**key).on_conflict_do_nothing())
        found = await s.scalars(select(InboxMark).filter_by(**key).with_for_update())
        return found.one()


def saved_matches(
    db: Database, matcher: LocalMatcher, item: Callable[[Mapping[str, Any], datetime], InboxItem]
) -> InboxSource:
    """What a person's saved searches with `inapp_enabled` find, each from when it was made.
    `item` makes an item of a card and the time it became ready."""

    async def source(
        user_id: int, since: datetime, until: datetime, limit: int
    ) -> Sequence[InboxItem]:
        async with db.read() as s:
            mine = select(SavedSearch).where(
                SavedSearch.user_id == user_id,
                SavedSearch.active.is_(True),
                SavedSearch.inapp_enabled.is_(True),
            )
            searches = list(await s.scalars(mine.order_by(SavedSearch.id)))
        wanted = []
        for saved in searches:
            try:
                condition = matcher.condition(saved.filters, saved.title_words)
            except LynxError as exc:  # the app's filters have changed since it was saved
                log.warning(
                    "inbox.search_skipped",
                    "A saved search no longer works",
                    user_id=user_id,
                    saved_search_id=saved.id,
                    reason=exc.message,
                )
                continue
            wanted.append((condition, max(saved.created_at, since)))
        if not wanted:
            return []
        return [item(card, at) for at, card in await matcher.newest(wanted, until, limit)]

    return source
