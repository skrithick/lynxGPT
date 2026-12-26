"""The inbox: what is new for a person, what they have read, and that mail has no part in it."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from local_example import LOCAL, NOW, build, record
from sqlalchemy import func, select

from lynxlib.accounts.models import User
from lynxlib.accounts.routes import router as accounts_router
from lynxlib.alerts import inbox as inbox_module
from lynxlib.alerts.digest import COMMIT_MARGIN, Alerts, Mail, send_digests
from lynxlib.alerts.inbox import KEEP, Inbox, InboxItem, InboxSource, saved_matches
from lynxlib.alerts.local import LocalMatcher
from lynxlib.alerts.mail import FakeMailer
from lynxlib.alerts.models import DigestLog, InboxMark, SavedSearch
from lynxlib.alerts.routes import router
from lynxlib.alerts.saved import create_saved, update_saved
from lynxlib.alerts.settings import AlertSettings
from lynxlib.cache import Cache
from lynxlib.core.clock import FixedClock
from lynxlib.core.errors import NotFound, ServiceUnavailable
from lynxlib.db import Database
from lynxlib.deps import Deps, Settings
from lynxlib.llm.fake import FakeLLM
from lynxlib.web.app import create_app

HOUR = timedelta(hours=1)
SETTINGS = AlertSettings(_env_file=None)
GOODS = [
    record("bike", "Mountain Bike", "Wheels", "Leeds", days=0.1),
    record("lamp", "Café Lamp", "Glow", "York", days=0.2),
    record("lamp-2", "Desk Lamp", "Glow", "Leeds", days=0.3),
    record("sofa", "Sofa", "Homely", "Leeds", days=0.3, active=False),
    record("old", "Old Bike", "Wheels", "Leeds", days=9),
]


def fixed(*items: InboxItem) -> InboxSource:
    """A source of these, which does what every source must."""

    async def source(
        _user_id: int, since: datetime, until: datetime, limit: int
    ) -> Sequence[InboxItem]:
        inside = [i for i in items if since < i.at <= until]
        return sorted(inside, key=lambda i: i.at, reverse=True)[:limit]

    return source


async def broken(*_: Any) -> Sequence[InboxItem]:
    raise ServiceUnavailable("being built")


def ago(id_: str, hours: float) -> InboxItem:
    return InboxItem(id_, id_.title(), NOW - hours * HOUR)


async def mk_user(db: Database, email: str = "u@example.com", days: float = 60) -> int:
    async with db.session() as s, s.begin():
        user = User(email=email, password_hash="x", created_at=NOW - timedelta(days=days))
        s.add(user)
        await s.flush()
        return user.id


async def unread(inbox: Inbox, uid: int) -> list[str]:
    found = await inbox.list(uid)
    left = [e.id for e in found.items if not e.read]
    assert found.unread == len(left)
    return left


async def test_the_sources_are_merged_newest_first(db: Database) -> None:
    sources = {"a": fixed(ago("one", 1), ago("three", 3)), "b": fixed(ago("two", 2))}
    found = await Inbox(db, FixedClock(NOW), sources).list(await mk_user(db))
    assert [(e.source, e.id, e.read) for e in found.items] == [
        ("a", "one", False),
        ("b", "two", False),
        ("a", "three", False),
    ]
    assert found.missing == []


async def test_what_is_too_old_or_not_settled_yet_is_left_out(db: Database) -> None:
    margin = COMMIT_MARGIN / HOUR
    source = fixed(ago("fresh", margin / 2), ago("settled", margin), ago("past", KEEP / HOUR + 1))
    inbox = Inbox(db, FixedClock(NOW), {"a": source})
    assert await unread(inbox, await mk_user(db)) == ["settled"]


async def test_what_came_before_the_account_counts_as_read(db: Database) -> None:
    inbox = Inbox(db, FixedClock(NOW), {"a": fixed(ago("after", 1), ago("before", 30))})
    uid = await mk_user(db, days=1)
    assert [(e.id, e.read) for e in (await inbox.list(uid)).items] == [
        ("after", False),
        ("before", True),
    ]
    await inbox.mark_read(uid, "a", "after")  # a row without `read_to` keeps that
    assert await unread(inbox, uid) == []
    with pytest.raises(NotFound):
        await inbox.list(uid + 1)


async def test_reading_one_and_reading_all(db: Database) -> None:
    clock = FixedClock(NOW)
    items = {"a": fixed(ago("x", 1), ago("y", 2)), "b": fixed(ago("x", 1.5))}
    inbox = Inbox(db, clock, items)
    uid, other = await mk_user(db), await mk_user(db, "other@example.com")
    await inbox.mark_read(uid, "a", "x")
    await inbox.mark_read(uid, "a", "x")
    found = await inbox.list(uid)
    assert [(e.source, e.id) for e in found.items if not e.read] == [("b", "x"), ("a", "y")]
    await inbox.mark_all_read(uid, {"a": NOW - 1 * HOUR})
    assert await unread(inbox, uid) == ["x"]  # of the other source
    await inbox.mark_all_read(uid, {"a": NOW - 9 * HOUR, "b": NOW - 1.5 * HOUR})
    assert await unread(inbox, uid) == []  # and an earlier time takes nothing back
    assert len(await unread(inbox, other)) == 3
    with pytest.raises(NotFound):
        await inbox.mark_read(uid, "c", "x")
    async with db.read() as s:
        assert await s.scalar(select(func.count()).select_from(InboxMark)) == 2


async def test_what_comes_after_reading_all_is_unread(db: Database) -> None:
    clock = FixedClock(NOW)
    inbox = Inbox(db, clock, {"a": fixed(ago("late", 0.1), ago("seen", 1))})
    uid = await mk_user(db)
    assert await unread(inbox, uid) == ["seen"]
    await inbox.mark_all_read(uid, {"a": NOW - 1 * HOUR})
    clock.advance(hours=1)
    assert await unread(inbox, uid) == ["late"]
    # A time that has not come yet would hide what is still to come.
    await inbox.mark_all_read(uid, {"a": NOW + 99 * HOUR})
    async with db.read() as s:
        assert await s.scalar(select(InboxMark.read_to)) == clock.now()


async def test_only_so_many_ids_are_kept(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(inbox_module, "IDS_KEPT", 2)
    inbox = Inbox(db, FixedClock(NOW), {"a": fixed()})
    uid = await mk_user(db)
    for id_ in ("one", "two", "three"):
        await inbox.mark_read(uid, "a", id_)
    async with db.read() as s:
        assert await s.scalar(select(InboxMark.read_ids)) == ["two", "three"]


async def test_a_source_that_fails_hides_no_other(db: Database) -> None:
    inbox = Inbox(db, FixedClock(NOW), {"a": broken, "b": fixed(ago("x", 1))})
    found = await inbox.list(await mk_user(db))
    assert ([e.id for e in found.items], found.missing) == (["x"], ["a"])


# --- saved searches -------------------------------------------------------------------------


def item(card: Any, at: datetime) -> InboxItem:
    return InboxItem(card["id"], card["title"], at, card["shop"])


@pytest.fixture
async def matcher(tmp_path: Path) -> AsyncIterator[LocalMatcher]:
    index = build(tmp_path / "goods.sqlite", GOODS)
    yield LocalMatcher(index)
    index.close()


async def save(db: Database, uid: int, days: float, **data: Any) -> int:
    clock = FixedClock(NOW - timedelta(days=days))
    given = {"inapp_enabled": True, **data}
    made = await create_saved(db, LOCAL.filters, clock, SETTINGS, uid, given)
    return int(made["id"])


async def test_each_saved_search_finds_what_came_after_it(
    db: Database, matcher: LocalMatcher
) -> None:
    uid = await mk_user(db)
    source = saved_matches(db, matcher, item)

    async def ids(limit: int = 10) -> list[str]:
        return [i.id for i in await source(uid, NOW - KEEP, NOW, limit)]

    assert await ids() == []
    await save(db, uid, 0.25, title_words=["lamp"])  # after the desk lamp
    assert await ids() == ["lamp"]
    await save(db, uid, 1, filters={"city": ["Leeds"]})
    assert await ids() == ["bike", "lamp", "lamp-2"]  # each once, and nothing that is gone
    assert await ids(2) == ["bike", "lamp"]
    await save(db, uid, 20, title_words=["bike"])
    assert await ids() == ["bike", "lamp", "lamp-2", "old"]
    found = await source(uid, NOW - KEEP, NOW, 1)
    assert found[0] == InboxItem("bike", "Mountain Bike", NOW - timedelta(days=0.1), "Wheels")


async def test_the_switches_of_a_saved_search(db: Database, matcher: LocalMatcher) -> None:
    uid = await mk_user(db)
    source = saved_matches(db, matcher, item)
    saved_id = await save(db, uid, 1, title_words=["bike"], email_enabled=False)

    async def count() -> int:
        return len(await source(uid, NOW - KEEP, NOW, 10))

    assert await count() == 1  # mail is off, and that changes nothing here
    for off in ({"inapp_enabled": False}, {"inapp_enabled": True, "active": False}):
        await update_saved(db, LOCAL.filters, uid, saved_id, off)
        assert await count() == 0


async def test_a_search_that_no_longer_works_is_skipped_alone(
    db: Database, matcher: LocalMatcher
) -> None:
    uid = await mk_user(db)
    gone = {"filters": {"gone": 1}, "title_words": [], "inapp_enabled": True}
    async with db.session() as s, s.begin():
        s.add(SavedSearch(user_id=uid, created_at=NOW - timedelta(days=5), **gone))
        # It says something, but limits nothing, and would match every record.
        nothing = gone | {"filters": {"cheap": False}}
        s.add(SavedSearch(user_id=uid, created_at=NOW - timedelta(days=5), **nothing))
    await save(db, uid, 1, title_words=["bike"])
    found = await saved_matches(db, matcher, item)(uid, NOW - KEEP, NOW, 10)
    assert [i.id for i in found] == ["bike"]


async def test_an_index_that_is_behind_is_a_missing_source(
    db: Database, matcher: LocalMatcher
) -> None:
    uid = await mk_user(db)
    await save(db, uid, 1, title_words=["bike"])
    inbox = Inbox(db, FixedClock(NOW + HOUR), {"goods": saved_matches(db, matcher, item)})
    assert (await inbox.list(uid)).missing == ["goods"]


async def test_mail_and_inbox_know_nothing_of_each_other(
    db: Database, matcher: LocalMatcher
) -> None:
    uid = await mk_user(db)
    await save(db, uid, 1, filters={"city": ["Leeds"]})
    clock, mailer = FixedClock(NOW), FakeMailer()
    inbox = Inbox(db, clock, {"goods": saved_matches(db, matcher, item)})

    def template(matches: Any, total: int, base_url: str) -> Mail:
        return Mail(f"{total} new", ", ".join(m["id"] for m in matches), "")

    alerts = Alerts(db, matcher, template, mailer, clock, SETTINGS)
    await inbox.mark_read(uid, "goods", "bike")
    assert (await send_digests(alerts)).sent == 1
    assert mailer.sent[0]["Subject"] == "2 new"  # what was read here is mailed all the same
    assert await unread(inbox, uid) == ["lamp-2"]  # and what was mailed is still unread
    async with db.read() as s:
        window = await s.scalar(select(DigestLog.window_end))
    await inbox.mark_all_read(uid, {"goods": NOW})
    async with db.read() as s:
        assert (await s.scalars(select(DigestLog.window_end))).all() == [window]


# --- over HTTP ------------------------------------------------------------------------------


@pytest.fixture
async def client(db: Database) -> AsyncIterator[httpx.AsyncClient]:
    settings = Settings(_env_file=None, scrypt_n=2**10, rate_auth_window_s=10**9)
    clock = FixedClock(NOW - timedelta(days=2))
    deps = Deps(settings, db, Cache.disabled(), FakeLLM(), clock)
    sources = {"a": fixed(ago("x", 1), ago("y", 2)), "b": broken}
    app = create_app(deps, mounts=[("auth", accounts_router()), ("inbox", router(sources))])
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test/api") as c:
        person = {"email": "me@example.com", "password": "correct horse"}
        token = (await c.post("/auth/register", json=person)).json()["token"]
        c.headers["Authorization"] = f"Bearer {token}"
        clock.set(NOW)
        yield c


async def test_the_routes(client: httpx.AsyncClient) -> None:
    found = (await client.get("/inbox")).json()
    assert (found["unread"], found["missing"]) == (2, ["b"])
    first = found["items"][0]
    assert set(first) == {"source", "id", "title", "detail", "at", "read"}
    assert datetime.fromisoformat(first["at"]) == NOW - HOUR
    reply = await client.post("/inbox/read", json={"source": "a", "id": "y"})
    assert (reply.status_code, reply.content) == (204, b"")
    assert [i["read"] for i in (await client.get("/inbox")).json()["items"]] == [False, True]
    # The time goes back as it came, so that it takes in the very item it is of.
    reply = await client.post("/inbox/read-all", json={"up_to": {"a": first["at"]}})
    assert reply.status_code == 204
    assert (await client.get("/inbox")).json()["unread"] == 0


async def test_the_routes_refuse(client: httpx.AsyncClient) -> None:
    for bad in ({}, {"source": "a", "id": ""}, {"source": "a", "id": "\0"}):
        assert (await client.post("/inbox/read", json=bad)).status_code == 422
    assert (await client.post("/inbox/read", json={"source": "c", "id": "x"})).status_code == 404
    for time in ("soon", "2026-12-26T10:00:00"):  # the second says no zone
        reply = await client.post("/inbox/read-all", json={"up_to": {"a": time}})
        assert reply.status_code == 422
    reply = await client.post("/inbox/read-all", json={"up_to": {"c\0": NOW.isoformat()}})
    assert reply.status_code == 404
    del client.headers["Authorization"]
    assert (await client.get("/inbox")).status_code == 401
    body = {"source": "a", "id": "x"}
    assert (await client.post("/inbox/read", json=body)).status_code == 401
    assert (await client.post("/inbox/read-all", json={"up_to": {}})).status_code == 401
