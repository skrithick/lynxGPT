"""Which notices are news."""

from __future__ import annotations

from datetime import timedelta

from test_answers import NOW, nitt_of

from lynxlib.alerts.inbox import InboxItem
from lynxlib.db import Database
from lynxlib.llm.fake import FakeLLM
from nitt.inbox import new_notices
from nitt.models import Notice

DAY = timedelta(days=1)


async def test_only_what_is_new_is_told(db: Database) -> None:
    nitt = nitt_of(db, FakeLLM())
    now = NOW.replace(tzinfo=None)
    first = now - 20 * DAY  # when the table was filled
    rows = {
        "filled, undated": (first, None),
        "filled, issued long before": (first, first - 400 * DAY),
        "filled, issued the week before": (first, first - 7 * DAY),
        "undated": (now - 2 * DAY, None),
        "found late": (now - 2 * DAY, now - 90 * DAY),
        "new": (now - 1 * DAY, now - 3 * DAY),
        "after the window": (now, now),
    }
    async with db.session() as s, s.begin():
        for title, (seen, issued) in rows.items():
            url = f"https://www.nitt.edu/{title}"
            times = {"first_seen_at": seen, "last_checked_at": seen, "published_at": issued}
            s.add(Notice(canonical_url=url, title=title, current_hash="h", **times))
    source = new_notices(nitt)
    found = await source(1, NOW - 30 * DAY, NOW - DAY / 2, 10)
    assert [i.title for i in found] == ["new", "undated", "filled, issued the week before"]
    issued = NOW - 3 * DAY
    assert found[0] == InboxItem(
        found[0].id, "new", NOW - DAY, f"Issued {issued.day} {issued:%b %Y}"
    )
    assert found[1].detail == ""
    assert [i.title for i in await source(1, NOW - 30 * DAY, NOW, 1)] == ["after the window"]
    assert await source(1, NOW - DAY / 2, NOW - DAY / 4, 10) == []
