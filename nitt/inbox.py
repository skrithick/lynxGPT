"""New notices, for the notifications of the website."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, or_, select

from lynxlib.alerts.inbox import InboxItem, InboxSource
from nitt.app import Nitt
from nitt.models import Notice

# A notice can be found long after it was issued, as all are when the table is first filled.
NEWS_FOR = timedelta(days=30)
FIRST_FILL = timedelta(days=1)


def _naive(at: datetime) -> datetime:
    return at.astimezone(UTC).replace(tzinfo=None)  # as the table has them


def new_notices(nitt: Nitt) -> InboxSource:
    """The same for everyone: the notices found since, but for those that were old by then."""

    async def source(
        _user_id: int, since: datetime, until: datetime, limit: int
    ) -> Sequence[InboxItem]:
        found = Notice.first_seen_at
        # One without a date is taken for new, unless it came with the first fill.
        filled = select(func.min(found) + FIRST_FILL).scalar_subquery()
        undated = Notice.published_at.is_(None) & (found > filled)
        wanted = (
            select(Notice.id, Notice.title, Notice.published_at, found)
            .where(found > _naive(since), found <= _naive(until))
            .where(or_(undated, Notice.published_at > found - NEWS_FOR))
            .order_by(found.desc(), Notice.id.desc())
            .limit(limit)
        )
        async with nitt.deps.db.read() as s:
            rows = (await s.execute(wanted)).all()
        return [
            InboxItem(
                id=str(id_),
                title=title,
                at=at.replace(tzinfo=UTC),
                detail=f"Issued {issued.day} {issued:%b %Y}" if issued else "",
            )
            for id_, title, issued, at in rows
        ]

    return source
