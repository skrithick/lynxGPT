"""Digests whose matches come from a local index."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from local_example import LOCAL, NOW, build, record
from sqlalchemy import select

from lynxlib.accounts.models import User
from lynxlib.alerts.digest import Alerts, Mail, send_digests
from lynxlib.alerts.local import LocalMatcher
from lynxlib.alerts.mail import FakeMailer
from lynxlib.alerts.models import DigestLog, SavedSearch
from lynxlib.alerts.saved import create_saved
from lynxlib.alerts.settings import AlertSettings
from lynxlib.core.clock import FixedClock
from lynxlib.core.errors import ServiceUnavailable, ValidationFailed
from lynxlib.db import Database
from lynxlib.search.local import LocalIndex

SETTINGS = AlertSettings(_env_file=None, digest_max_records=2)
MINUTE = timedelta(minutes=1)
GOODS = [
    record("bike", "Mountain Bike", "Wheels", "Leeds", days=0.1),
    record("lamp", "Café Lamp", "Glow", "York", days=0.2),
    record("lamp-2", "Desk Lamp", "Glow", "Leeds", days=0.3),
    record("sofa", "Sofa", "Homely", "Leeds", days=0.3, active=False),
    record("old", "Old Bike", "Wheels", "Leeds", days=9),
]


@pytest.fixture
async def matcher(tmp_path: Path) -> AsyncIterator[LocalMatcher]:
    index = build(tmp_path / "goods.sqlite", GOODS)
    yield LocalMatcher(index)
    index.close()


async def names(
    matcher: LocalMatcher, *searches: tuple[Mapping[str, Any], Sequence[str]], limit: int = 10
) -> tuple[list[str], int]:
    conditions = [matcher.condition(filters, words) for filters, words in searches]
    found, total = await matcher.find(conditions, NOW - timedelta(days=1), NOW, limit)
    return [m["id"] for m in found], total


async def test_what_matches(matcher: LocalMatcher) -> None:
    assert await names(matcher, ({"city": ["Leeds"]}, [])) == (["lamp-2", "bike"], 2)
    assert await names(matcher, ({}, ["CAFE"])) == (["lamp"], 1)
    assert await names(matcher, ({"city": "Leeds"}, ["lamp", "sofa"])) == (["lamp-2"], 1)
    both = ({"shop": ["wheels"]}, []), ({}, ["lamp"])
    assert await names(matcher, *both) == (["lamp", "lamp-2", "bike"], 3)
    assert await names(matcher, *both, limit=1) == (["lamp"], 3)
    # A filter that limits nothing would match every record.
    assert await names(matcher, ({"cheap": False}, [])) == ([], 0)


@pytest.mark.parametrize("filters", [{}, {"colour": "red"}, {"size": 99}, {"shop": [" "]}])
def test_a_search_that_no_longer_works(matcher: LocalMatcher, filters: dict[str, Any]) -> None:
    with pytest.raises(ValidationFailed):
        matcher.condition(filters, [])


async def test_an_index_that_is_behind_says_so(matcher: LocalMatcher) -> None:
    condition = matcher.condition({}, ["lamp"])
    with pytest.raises(ServiceUnavailable):
        await matcher.find([condition], NOW, NOW + MINUTE, 10)


async def test_a_digest(db: Database, matcher: LocalMatcher, tmp_path: Path) -> None:
    clock = FixedClock(NOW - timedelta(days=1))
    async with db.session() as s, s.begin():
        user = User(email="u@example.com", password_hash="x", created_at=datetime.now(UTC))
        s.add(user)
        await s.flush()
        uid = user.id
        s.add(SavedSearch(user_id=uid, filters={"gone": 1}, title_words=[], created_at=NOW))
    await create_saved(
        db, LOCAL.filters, clock, SETTINGS, uid, {"filters": {"shop": ["glow", "wheels"]}}
    )

    def template(matches: Sequence[Mapping[str, Any]], total: int, base_url: str) -> Mail:
        return Mail(f"{total} new", ", ".join(m["title"] for m in matches), "")

    mailer = FakeMailer()
    clock.set(NOW)
    alerts = Alerts(db, matcher, template, mailer, clock, SETTINGS)
    assert (await send_digests(alerts)).sent == 1
    assert mailer.sent[0]["Subject"] == "3 new"
    # The index stops being synced: the digest fails, and the window waits for it.
    clock.advance(days=1)
    assert (await send_digests(alerts)).failed == 1
    later = [*GOODS, record("late", "Late Lamp", "Glow", posted=NOW + timedelta(hours=1))]
    fresh: LocalIndex = build(tmp_path / "later.sqlite", later, now=clock.now())
    try:
        alerts = Alerts(db, LocalMatcher(fresh), template, mailer, clock, SETTINGS)
        assert (await send_digests(alerts)).sent == 1
    finally:
        fresh.close()
    assert mailer.sent[1]["Subject"] == "1 new"
    async with db.read() as s:
        logged = await s.scalars(select(DigestLog).order_by(DigestLog.id))
        assert [row.status for row in logged] == ["sent", "failed", "sent"]
