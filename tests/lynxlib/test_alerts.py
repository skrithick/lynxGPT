"""Saved searches, the daily email of new matches, mail and the schedule."""

from __future__ import annotations

import asyncio
import logging
import smtplib
import ssl
import subprocess
import sys
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from email import message_from_bytes, policy
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest
from example import FILTERS, SEARCH, Listing
from pydantic import SecretStr, ValidationError
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection

from lynxlib.accounts.models import User
from lynxlib.alerts import digest
from lynxlib.alerts.digest import (
    Alerts,
    digest_status,
    plain_template,
    send_digests,
    send_test_email,
)
from lynxlib.alerts.mail import EmailDisabledError, FakeMailer, SmtpMailer, build_message
from lynxlib.alerts.models import DigestLog, SavedSearch
from lynxlib.alerts.saved import create_saved, delete_saved, list_saved, update_saved
from lynxlib.alerts.schedule import next_run_at, notification_status, run_loop, should_run
from lynxlib.alerts.settings import AlertSettings
from lynxlib.core.clock import FixedClock
from lynxlib.core.errors import NotFound, ValidationFailed
from lynxlib.db import Base, Database, DbSettings
from lynxlib.registry.models import Site

ROOT = Path(__file__).resolve().parents[2]
MARGIN = timedelta(minutes=10)


def settings(**kw: Any) -> AlertSettings:
    return AlertSettings(_env_file=None, **kw)


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock()


@pytest.fixture
def mailer() -> FakeMailer:
    return FakeMailer()


def make_alerts(db: Database, clock: FixedClock, mailer: Any, **kw: Any) -> Alerts:
    return Alerts(db, SEARCH, plain_template(SEARCH), mailer, clock, settings(**kw))


@pytest.fixture
def alerts(db: Database, clock: FixedClock, mailer: FakeMailer) -> Alerts:
    return make_alerts(db, clock, mailer)


async def mk_user(db: Database, email: str = "u@example.com") -> int:
    async with db.session() as s, s.begin():
        u = User(email=email, password_hash="x", created_at=datetime(2020, 1, 1, tzinfo=UTC))
        s.add(u)
        await s.flush()
        return u.id


async def mk_saved(
    db: Database, uid: int, created: datetime, words: list[str] | None = None, **kw: Any
) -> int:
    filters = {k: kw.pop(k) for k in list(kw) if k not in ("active", "email_enabled")}
    async with db.session() as s, s.begin():
        row = SavedSearch(
            user_id=uid, created_at=created, filters=filters, title_words=words or [], **kw
        )
        s.add(row)
        await s.flush()
        return row.id


async def mk_site(db: Database, slug: str = "acme") -> int:
    async with db.session() as s, s.begin():
        site = Site(slug=slug, name=slug.title(), url=f"https://{slug}.test")
        s.add(site)
        await s.flush()
        return site.id


async def add_listing(
    db: Database, site_id: int, record_id: str, title: str, seen: datetime, **kw: Any
) -> None:
    kw.setdefault("company", "Acme")
    kw.setdefault("url", f"https://x.test/{record_id}")
    async with db.session() as s, s.begin():
        s.add(
            Listing(
                id=record_id,
                site_id=site_id,
                title=title,
                content_hash=record_id,
                first_seen_at=seen,
                last_seen_at=seen,
                updated_at=seen,
                **kw,
            )
        )


async def logs(db: Database) -> list[DigestLog]:
    async with db.read() as s:
        return list((await s.scalars(select(DigestLog).order_by(DigestLog.id))).all())


async def watermark(alerts: Alerts, uid: int) -> datetime | None:
    status = await notification_status(alerts.db, alerts.clock, alerts.settings, uid)
    return status["watermark"]


def parts(msg: EmailMessage) -> tuple[str, str]:
    text = msg.get_body(("plain",))
    html = msg.get_body(("html",))
    assert text is not None and html is not None
    return text.get_content(), html.get_content()


async def seed(alerts: Alerts, *emails: str) -> list[int]:
    """People who each want Acme's listings, and one new listing."""
    now = alerts.clock.now()
    uids = [await mk_user(alerts.db, e) for e in emails or ("u@example.com",)]
    for uid in uids:
        await mk_saved(alerts.db, uid, now - timedelta(days=1), company="acme")
    await add_listing(alerts.db, await mk_site(alerts.db), "j1", "Dev", now - timedelta(hours=1))
    return uids


class PickyMailer(FakeMailer):
    """Fails for the addresses in `refuse`."""

    def __init__(self, *refuse: str) -> None:
        super().__init__()
        self.refuse = set(refuse)

    async def send(self, msg: EmailMessage) -> None:
        if msg["To"] in self.refuse:
            raise smtplib.SMTPRecipientsRefused({str(msg["To"]): (550, b"no such box")})
        await super().send(msg)


# --- matching -------------------------------------------------------------------------------------

MATCH_CASES: list[tuple[str, dict[str, Any], list[str], dict[str, Any], bool]] = [
    ("company-substring", {"company": "acm"}, [], {}, True),
    ("company-miss", {"company": "zzz"}, [], {}, False),
    ("location", {"location": "berlin"}, [], {"location": "Berlin, Germany"}, True),
    ("location-miss", {"location": "paris"}, [], {"location": "Berlin, Germany"}, False),
    ("word-any", {}, ["java", "RUST"], {"title": "Senior Rust Dev"}, True),
    ("word-miss", {}, ["java"], {"title": "Senior Rust Dev"}, False),
    ("word-percent", {}, ["100%"], {"title": "100% Remote"}, True),
    ("word-percent-literal", {}, ["1%e"], {"title": "100 Remote"}, False),
    ("word-underscore-literal", {}, ["a_c"], {"title": "abc"}, False),
    ("type-letters-only", {"job_type": "Full-time"}, [], {"job_type": "FULL_TIME"}, True),
    ("type-miss", {"job_type": "Full-time"}, [], {"job_type": "PART_TIME"}, False),
    ("skills-all", {"skills_all": ["python", "sql"]}, [], {"skills": ["Python", "SQL"]}, True),
    ("skills-partial", {"skills_all": ["python", "go"]}, [], {"skills": ["Python"]}, False),
    ("salary", {"min_salary": 100000}, [], {"salary_max": 120000}, True),
    ("salary-low", {"min_salary": 150000}, [], {"salary_max": 120000}, False),
    ("remote-true", {"remote": True}, [], {"remote": True}, True),
    ("remote-mismatch", {"remote": True}, [], {"remote": False}, False),
    ("remote-false", {"remote": False}, [], {"remote": False}, True),
    ("date", {"posted_after": "2026-01-01"}, [], {}, True),
    ("date-miss", {"posted_after": "2026-02-01"}, [], {}, False),
    ("site", {"site": "acme"}, [], {}, True),
    ("all-must-match", {"company": "acme", "location": "paris"}, [], {"location": "Bonn"}, False),
    ("filter-and-word", {"company": "acme"}, ["cook"], {}, False),
]


@pytest.mark.parametrize(
    ("filters", "words", "listing", "expected"),
    [pytest.param(f, w, rec, e, id=i) for i, f, w, rec, e in MATCH_CASES],
)
async def test_matching_rules(
    alerts: Alerts,
    filters: dict[str, Any],
    words: list[str],
    listing: dict[str, Any],
    expected: bool,
) -> None:
    now = alerts.clock.now()
    uid = await mk_user(alerts.db)
    await mk_saved(alerts.db, uid, now - timedelta(days=5), words, **filters)
    listing = {"title": "Engineer", **listing}
    site = await mk_site(alerts.db)
    await add_listing(
        alerts.db, site, "j1", listing.pop("title"), now - timedelta(days=1), **listing
    )
    r = await send_digests(alerts)
    assert (r.sent, r.empty) == ((1, 0) if expected else (0, 1))


async def test_window_and_new_record_rules(alerts: Alerts, clock: FixedClock) -> None:
    now = clock.now()
    then = now - timedelta(days=2)
    uid = await mk_user(alerts.db)
    await mk_saved(alerts.db, uid, now - timedelta(days=9), company="acme")
    clock.set(then)
    assert (await send_digests(alerts)).empty == 1
    clock.set(now)
    site = await mk_site(alerts.db)
    cases: list[tuple[str, datetime, dict[str, Any]]] = [
        ("at-wm", then - MARGIN, {}),
        ("after", then - MARGIN + timedelta(seconds=1), {}),
        ("at-end", now - MARGIN, {}),
        ("too-new", now - MARGIN + timedelta(seconds=1), {}),
        ("inactive", now - timedelta(hours=1), {"is_active": False}),
    ]
    for rid, seen, kw in cases:
        await add_listing(alerts.db, site, rid, rid, seen, **kw)
    assert (await send_digests(alerts)).sent == 1
    row = (await logs(alerts.db))[-1]
    assert sorted(row.record_ids) == ["after", "at-end"]
    assert (row.status, row.window_start, row.window_end) == ("sent", then - MARGIN, now - MARGIN)
    assert await watermark(alerts, uid) == now - MARGIN


async def test_window_starts_at_earliest_enrolled_search(alerts: Alerts) -> None:
    now = alerts.clock.now()
    t1, t2 = now - timedelta(days=3), now - timedelta(days=1)
    uid = await mk_user(alerts.db)
    await mk_saved(alerts.db, uid, t2, company="acme")
    await mk_saved(alerts.db, uid, t1, company="beta")
    await mk_saved(alerts.db, uid, now - timedelta(days=20), company="x", active=False)
    await send_digests(alerts)
    assert [r.window_start for r in await logs(alerts.db)] == [t1]


async def test_old_window_does_not_reach_behind_new_searches(
    alerts: Alerts, clock: FixedClock
) -> None:
    now = clock.now()
    uid = await mk_user(alerts.db)
    old = await mk_saved(alerts.db, uid, now - timedelta(days=40), company="acme")
    clock.set(now - timedelta(days=30))
    await send_digests(alerts)
    await delete_saved(alerts.db, uid, old)
    await mk_saved(alerts.db, uid, now - timedelta(days=1), company="acme")
    clock.set(now)
    site = await mk_site(alerts.db)
    await add_listing(alerts.db, site, "old", "Old", now - timedelta(days=10))
    assert (await send_digests(alerts)).empty == 1
    assert (await logs(alerts.db))[-1].window_start == now - timedelta(days=1)


async def test_enrollment(alerts: Alerts) -> None:
    now = alerts.clock.now()
    a, b = await mk_user(alerts.db, "a@x.com"), await mk_user(alerts.db, "b@x.com")
    await mk_saved(alerts.db, a, now, company="acme", active=False)
    await mk_saved(alerts.db, b, now, company="acme", email_enabled=False)
    assert (await send_digests(alerts)).users == 0
    assert await logs(alerts.db) == []
    assert await digest_status(alerts.db) == []


async def test_union_dedup_cap_and_total(
    db: Database, clock: FixedClock, mailer: FakeMailer
) -> None:
    alerts = make_alerts(db, clock, mailer)
    now = clock.now()
    uid = await mk_user(db)
    await mk_saved(db, uid, now - timedelta(days=2), company="acme")
    await mk_saved(db, uid, now - timedelta(days=2), ["engineer"])
    sa, sb = await mk_site(db, "acme"), await mk_site(db, "beta")
    seen = now - timedelta(hours=1)
    await add_listing(db, sa, "j1", "Engineer", seen)
    await add_listing(db, sb, "j2", "Zed Engineer", seen, company="Beta")
    await add_listing(db, sb, "j3", "Cook", seen, company="Beta")
    await send_digests(alerts)
    (row,) = await logs(db)
    assert (row.record_ids, row.record_count) == (["j1", "j2"], 2)

    capped = make_alerts(db, clock, mailer, digest_max_records=1)
    clock.set(now + timedelta(days=1))
    for rid, title in (("j4", "A"), ("j5", "B"), ("j6", "C")):
        await add_listing(db, sb, rid, title, now + timedelta(hours=1))
    await send_digests(capped)
    assert (await logs(db))[-1].record_ids == ["j4"]
    msg = mailer.sent[-1]
    assert msg["Subject"] == "3 new matches for your saved searches"
    text, html = parts(msg)
    assert "and 2 more" in text and "and 2 more" in html


async def test_template_gets_id_title_and_summary(
    db: Database, clock: FixedClock, mailer: FakeMailer
) -> None:
    seen: list[Any] = []
    plain = plain_template(SEARCH)

    def template(matches: Any, total: int, base_url: str) -> Any:
        seen.append((matches, total, base_url))
        return plain(matches, total, base_url)

    alerts = Alerts(db, SEARCH, template, mailer, clock, settings())
    await seed(alerts)
    await send_digests(alerts)
    ((matches, total, base_url),) = seen
    assert total == 1 and base_url == "http://localhost:5173"
    assert set(matches[0]) == {"id", "title", *SEARCH.summary}
    assert (matches[0]["id"], matches[0]["company"]) == ("j1", "Acme")


async def test_empty_moves_the_window_without_mail(alerts: Alerts, mailer: FakeMailer) -> None:
    now = alerts.clock.now()
    uid = await mk_user(alerts.db)
    await mk_saved(alerts.db, uid, now - timedelta(days=1), company="nothing")
    r = await send_digests(alerts)
    assert (r.users, r.empty, r.sent) == (1, 1, 0)
    (row,) = await logs(alerts.db)
    assert (row.status, row.record_count, row.record_ids) == ("empty", 0, [])
    assert await watermark(alerts, uid) == now - MARGIN and mailer.sent == []


async def test_default_template_escapes_and_links_only_web_addresses(
    alerts: Alerts, mailer: FakeMailer
) -> None:
    now = alerts.clock.now()
    uid = await mk_user(alerts.db, "me@example.com")
    await mk_saved(alerts.db, uid, now - timedelta(days=1), ["dev"])
    site = await mk_site(alerts.db)
    seen = now - timedelta(hours=1)
    await add_listing(alerts.db, site, "j1", "Dev <script>x</script>", seen)
    await add_listing(alerts.db, site, "j2", "Dev & Co", seen, url="javascript:alert(1)")
    assert (await send_digests(alerts)).sent == 1
    msg = mailer.sent[0]
    assert msg["To"] == "me@example.com"
    assert msg["Subject"] == "2 new matches for your saved searches"
    text, html = parts(msg)
    assert "<script>" not in html and "&lt;script&gt;" in html and "Dev &amp; Co" in html
    assert 'href="https://x.test/j1"' in html and "javascript:" not in html + text
    link = "http://localhost:5173/notifications"
    assert link in text and link in html
    (row,) = await logs(alerts.db)
    assert (row.status, row.record_count) == ("sent", 2)


# --- failures -------------------------------------------------------------------------------------


async def test_one_failing_address_does_not_stop_the_others_and_is_retried(
    db: Database, clock: FixedClock
) -> None:
    mailer = PickyMailer("a@x.com")
    alerts = make_alerts(db, clock, mailer)
    bad, _good = await seed(alerts, "a@x.com", "b@x.com")
    now = clock.now()
    r = await send_digests(alerts)
    assert (r.users, r.sent, r.failed) == (2, 1, 1)
    assert [m["To"] for m in mailer.sent] == ["b@x.com"]
    failed = next(x for x in await logs(db) if x.status == "failed")
    assert failed.error == "SMTPRecipientsRefused: 550" and failed.record_ids == ["j1"]
    assert await watermark(alerts, bad) is None

    mailer.refuse = set()
    clock.set(now + timedelta(days=1))
    r = await send_digests(alerts)
    assert (r.sent, r.empty) == (1, 1)
    assert mailer.sent[-1]["To"] == "a@x.com"
    assert "Dev" in parts(mailer.sent[-1])[0]
    assert await watermark(alerts, bad) == clock.now() - MARGIN


async def test_stored_error_and_log_hold_no_address_or_password(
    db: Database, clock: FixedClock, caplog: pytest.LogCaptureFixture
) -> None:
    class Broken(FakeMailer):
        async def send(self, msg: EmailMessage) -> None:
            raise smtplib.SMTPAuthenticationError(535, b"hunter2 rejected for secret@x.com")

    caplog.set_level(logging.INFO, logger="lynx")
    alerts = make_alerts(db, clock, Broken())
    await seed(alerts, "secret@x.com")
    await send_digests(alerts)
    (row,) = await logs(db)
    assert row.error == "SMTPAuthenticationError: 535"
    logged = str([getattr(r, "lynx", r.getMessage()) for r in caplog.records])
    assert "secret@x.com" not in logged and "hunter2" not in logged and "digest.failed" in logged


async def test_bad_headers_neither_add_one_nor_stop_the_others(
    db: Database, clock: FixedClock, mailer: FakeMailer
) -> None:
    def template(matches: Any, total: int, base_url: str) -> Any:
        mail = plain_template(SEARCH)(matches, total, base_url)
        return type(mail)(f"{matches[0]['title']} é", mail.text, mail.html)

    alerts = Alerts(db, SEARCH, template, mailer, clock, settings())
    now = clock.now()
    for email in ("a@x.com\r\nBcc: evil@x.com", "n\0@x.com", "ü@exämple.com", "b@x.com"):
        uid = await mk_user(db, email.replace("\0", "\x01"))
        await mk_saved(db, uid, now - timedelta(days=1), company="acme")
    title = "Dev\r\nBcc: evil@x.com\n =?utf-8?q?=0D=0ABcc=3A_evil=40x=2Ecom?="
    await add_listing(db, await mk_site(db), "j1", title, now - timedelta(hours=1))
    r = await send_digests(alerts)
    assert (r.sent, r.failed) == (2, 2)
    assert [m["To"] for m in mailer.sent] == ["ü@exämple.com", "b@x.com"]
    for msg in mailer.sent:
        wire = message_from_bytes(msg.as_bytes(policy=policy.SMTP), policy=policy.default)
        assert wire.keys().count("Bcc") == 0 and wire["Subject"].startswith("Dev Bcc:")
        assert "\n" not in wire["Subject"] and "é" in wire["Subject"]


@pytest.mark.parametrize(
    "address",
    ["", "x", "a@x.com\nBcc: b@y.com", "a@x.com,b@y.com", "a,b@y.com", "a\0@x.com", "a@x.com "],
)
def test_build_message_refuses_what_is_not_one_address(address: str) -> None:
    with pytest.raises(ValidationFailed):
        build_message(settings(), address, "s", "t", "<p>h</p>")


async def test_broken_saved_search_is_skipped_alone(
    alerts: Alerts, mailer: FakeMailer, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="lynx")
    now = alerts.clock.now()
    mixed = await mk_user(alerts.db, "a@x.com")
    broken = await mk_user(alerts.db, "b@x.com")
    fine = await mk_user(alerts.db, "c@x.com")
    then = now - timedelta(days=1)
    for uid in (mixed, broken):
        await mk_saved(alerts.db, uid, then, level="senior")  # a filter the app has dropped
        await mk_saved(alerts.db, uid, then, min_salary="lots")
    await mk_saved(alerts.db, mixed, then, company="acme")
    await mk_saved(alerts.db, fine, then, company="acme")
    await add_listing(alerts.db, await mk_site(alerts.db), "j1", "Dev", now - timedelta(hours=1))
    r = await send_digests(alerts)
    assert (r.users, r.sent, r.failed) == (2, 2, 0)
    assert [m["To"] for m in mailer.sent] == ["a@x.com", "c@x.com"]
    # Nothing usable: the window stays, so nothing is lost once the filters work again.
    assert await watermark(alerts, broken) is None
    events = [r.lynx[1] for r in caplog.records if hasattr(r, "lynx")]
    assert events.count("digest.search_skipped") == 4


async def test_a_template_that_fails_is_recorded(
    db: Database, clock: FixedClock, mailer: FakeMailer
) -> None:
    def template(matches: Any, total: int, base_url: str) -> Any:
        raise KeyError("u@example.com")

    alerts = Alerts(db, SEARCH, template, mailer, clock, settings())
    await seed(alerts)
    assert (await send_digests(alerts)).failed == 1
    (row,) = await logs(db)
    assert (row.status, row.error) == ("failed", "KeyError")


async def test_a_failure_while_matching_is_logged_and_the_window_stays(
    alerts: Alerts, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    (uid,) = await seed(alerts, "secret@x.com")

    async def broken(*_args: Any) -> Any:
        raise RuntimeError("could not match for secret@x.com")

    monkeypatch.setattr(digest, "_find_matches", broken)
    assert (await send_digests(alerts, dry_run=True)).failed == 1
    assert await logs(alerts.db) == []
    r = await send_digests(alerts)
    assert (r.users, r.failed) == (1, 1)
    (row,) = await logs(alerts.db)
    assert (row.status, row.error) == ("failed", "matching: RuntimeError")
    assert await watermark(alerts, uid) is None
    monkeypatch.undo()
    clock.advance(days=1)
    assert (await send_digests(alerts)).sent == 1


async def test_a_failure_that_cannot_be_logged_does_not_stop_the_others(
    alerts: Alerts, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="lynx")
    a, _b = await seed(alerts, "a@x.com", "b@x.com")
    real = digest._claim

    async def claim(alerts: Alerts, user_id: int, dry_run: bool) -> Any:
        if user_id == a:
            raise RuntimeError("boom")
        return await real(alerts, user_id, dry_run)

    def no_clock() -> datetime:
        raise RuntimeError("and no row either")

    async def record(alerts: Alerts, user_id: int, reason: str) -> None:
        monkeypatch.setattr(alerts.clock, "now", no_clock)
        try:
            await record_failure(alerts, user_id, reason)
        finally:
            monkeypatch.undo()
            monkeypatch.setattr(digest, "_claim", claim)

    record_failure = digest._record_failure
    monkeypatch.setattr(digest, "_claim", claim)
    monkeypatch.setattr(digest, "_record_failure", record)
    r = await send_digests(alerts)
    assert (r.failed, r.sent) == (1, 1)
    events = [r.lynx[1] for r in caplog.records if hasattr(r, "lynx")]
    assert "digest.unlogged" in events


async def test_dry_run(alerts: Alerts, mailer: FakeMailer) -> None:
    (uid,) = await seed(alerts)
    r = await send_digests(alerts, dry_run=True)
    assert (r.dry_run, r.sent) == (1, 0) and mailer.sent == []
    (row,) = await logs(alerts.db)
    assert (row.status, row.record_ids) == ("dry_run", ["j1"])
    assert await watermark(alerts, uid) is None
    # dry run does not need working email
    mailer.enabled = False
    assert (await send_digests(alerts, dry_run=True)).dry_run == 1


async def test_user_filter(alerts: Alerts) -> None:
    _a, b = await seed(alerts, "a@x.com", "b@x.com")
    assert (await send_digests(alerts, user_id=b)).users == 1


async def test_disabled_raises(alerts: Alerts, mailer: FakeMailer) -> None:
    mailer.enabled = False
    with pytest.raises(EmailDisabledError):
        await send_digests(alerts)
    with pytest.raises(EmailDisabledError):
        await send_test_email(mailer, alerts.settings, "x@example.com")


async def test_send_test_email(mailer: FakeMailer) -> None:
    await send_test_email(mailer, settings(), "x@example.com")
    assert mailer.sent[0]["To"] == "x@example.com"


async def test_digest_status(alerts: Alerts) -> None:
    now = alerts.clock.now()
    uid = await mk_user(alerts.db, "me@example.com")
    await mk_saved(alerts.db, uid, now, company="acme")
    await mk_saved(alerts.db, uid, now, company="beta")
    (row,) = await digest_status(alerts.db)
    assert (row["email"], row["searches"], row["last_status"]) == ("me@example.com", 2, None)
    await send_digests(alerts)
    (row,) = await digest_status(alerts.db)
    assert (row["last_status"], row["last_at"], row["watermark"]) == ("empty", now, now)


# --- transactions and double sends: they need commits, so a database of their own ----------------


@pytest.fixture
async def committed(fresh: AsyncConnection, fresh_url: str) -> AsyncIterator[Database]:
    db = Database.from_settings(DbSettings(_env_file=None, database_url=fresh_url))
    assert db.engine is not None
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield db
    await db.dispose()


class BlockingMailer(FakeMailer):
    def __init__(self, db: Database) -> None:
        super().__init__()
        self.db = db
        self.held: list[int] = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def send(self, msg: EmailMessage) -> None:
        assert self.db.engine is not None
        self.held.append(self.db.engine.pool.checkedout())  # type: ignore[attr-defined]
        self.started.set()
        await self.release.wait()
        await super().send(msg)


async def test_no_connection_is_held_while_sending_and_a_second_run_skips(
    committed: Database, clock: FixedClock
) -> None:
    mailer = BlockingMailer(committed)
    alerts = make_alerts(committed, clock, mailer)
    await seed(alerts)
    first = asyncio.create_task(send_digests(alerts))
    await asyncio.wait_for(mailer.started.wait(), 10)
    assert mailer.held == [0]
    assert [r.status for r in await logs(committed)] == ["sending"]

    clock.advance(minutes=14)
    second = await asyncio.wait_for(send_digests(alerts), 10)
    assert (second.users, second.sent, second.failed) == (0, 0, 0)

    mailer.release.set()
    assert (await first).sent == 1
    assert len(mailer.sent) == 1
    assert [r.status for r in await logs(committed)] == ["sent"]


async def test_runs_at_the_same_time_send_one_mail(
    committed: Database, clock: FixedClock, mailer: FakeMailer
) -> None:
    alerts = make_alerts(committed, clock, mailer)
    await seed(alerts)
    results = await asyncio.gather(*(send_digests(alerts) for _ in range(4)))
    assert sum(r.sent for r in results) == 1 and len(mailer.sent) == 1


async def test_abandoned_send_counts_as_failed(alerts: Alerts, clock: FixedClock) -> None:
    (uid,) = await seed(alerts)
    await send_digests(alerts)
    async with alerts.db.session() as s, s.begin():  # as if the process had died while sending
        await s.execute(update(DigestLog).values(status="sending"))
    clock.advance(minutes=15)
    assert (await send_digests(alerts)).sent == 1
    first, second = await logs(alerts.db)
    assert (first.status, second.status) == ("failed", "sent")
    assert first.error and second.record_ids == ["j1"]
    assert await watermark(alerts, uid) == clock.now() - MARGIN


# --- the end of the window ------------------------------------------------------------------------


async def test_a_record_committed_after_the_digest_is_mailed_by_the_next(
    alerts: Alerts, clock: FixedClock, mailer: FakeMailer
) -> None:
    await seed(alerts)
    now = clock.now()
    assert (await send_digests(alerts)).sent == 1
    # A sync that had stamped its rows before the digest looked, and committed after it.
    site = await mk_site(alerts.db, "beta")
    await add_listing(alerts.db, site, "j2", "Late", now - timedelta(minutes=1))
    clock.advance(days=1)
    assert (await send_digests(alerts)).sent == 1
    clock.advance(days=1)
    assert (await send_digests(alerts)).empty == 1
    assert [r.record_ids for r in await logs(alerts.db)] == [["j1"], ["j2"], []]


async def test_a_search_saved_within_the_margin(
    alerts: Alerts, clock: FixedClock, mailer: FakeMailer
) -> None:
    now = clock.now()
    saved_at = now - timedelta(minutes=2)
    uid = await mk_user(alerts.db)
    await mk_saved(alerts.db, uid, saved_at, company="acme")
    site = await mk_site(alerts.db)
    await add_listing(alerts.db, site, "j1", "Dev", now - timedelta(minutes=1))
    assert (await send_digests(alerts)).empty == 1
    (row,) = await logs(alerts.db)
    assert (row.window_start, row.window_end) == (saved_at, saved_at)
    for expected in ("sent", "empty"):
        clock.advance(days=1)
        await send_digests(alerts)
        assert (await logs(alerts.db))[-1].status == expected
    assert [r.record_ids for r in await logs(alerts.db)] == [[], ["j1"], []]


# --- saved searches -------------------------------------------------------------------------------


async def test_create_cleans_and_keeps_the_filters_as_sent(db: Database, clock: FixedClock) -> None:
    uid = await mk_user(db)
    saved = await create_saved(
        db,
        FILTERS,
        clock,
        settings(),
        uid,
        {
            "filters": {
                "company": "  Acme ",
                "location": "",
                "posted_after": "2026-01-02",
                "skills_all": ["SQL", "Go"],
                "remote": False,
                "min_salary": 0,
            },
            "title_words": ["Python", " python ", "Big   Data", ""],
        },
    )
    assert saved["filters"] == {
        "company": "  Acme ",
        "posted_after": "2026-01-02",
        "skills_all": ["SQL", "Go"],
        "remote": False,
        "min_salary": 0,
    }
    assert saved["title_words"] == ["Python", "Big Data"]
    assert (saved["active"], saved["email_enabled"], saved["inapp_enabled"]) == (True, True, False)
    assert saved["created_at"] == clock.now()
    assert await list_saved(db, uid) == [saved]


async def test_dates_given_as_dates_survive_storage(db: Database, clock: FixedClock) -> None:
    uid = await mk_user(db)
    data = {"filters": {"posted_after": date(2026, 1, 2)}}
    saved = await create_saved(db, FILTERS, clock, settings(), uid, data)
    assert saved["filters"] == {"posted_after": "2026-01-02"}


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"filters": {}},
        {"filters": {"company": "  "}},
        {"title_words": [" "]},
        {"email_enabled": True},
        {"bogus": 1},
        {"filters": {"bogus": "x"}},
        {"filters": {"company": "a", "include_inactive": True}},
        {"filters": {"min_salary": "lots"}},
        {"filters": {"company": "a\0"}},
        {"filters": {"posted_after": "2026-01-02\0"}},
        {"filters": {"company": "a" * 5000}},
        {"title_words": ["a\0"]},
        {"title_words": ["a" * 101]},
        {"title_words": [f"w{i}" for i in range(21)]},
        {"title_words": "python"},
    ],
)
async def test_create_refuses(db: Database, clock: FixedClock, data: dict[str, Any]) -> None:
    uid = await mk_user(db)
    with pytest.raises(ValidationFailed):
        await create_saved(db, FILTERS, clock, settings(), uid, data)
    assert await list_saved(db, uid) == []


async def test_a_person_has_a_limited_number(db: Database, clock: FixedClock) -> None:
    uid = await mk_user(db)
    two = settings(saved_searches_max=2)
    for word in ("a", "b"):
        await create_saved(db, FILTERS, clock, two, uid, {"title_words": [word]})
    with pytest.raises(ValidationFailed, match="at most 2"):
        await create_saved(db, FILTERS, clock, two, uid, {"title_words": ["c"]})
    assert settings().saved_searches_max == 50


async def test_update_delete_and_ownership(db: Database, clock: FixedClock) -> None:
    a, b = await mk_user(db, "a@x.com"), await mk_user(db, "b@x.com")
    saved = await create_saved(db, FILTERS, clock, settings(), a, {"filters": {"company": "x"}})
    sid = saved["id"]
    changed = await update_saved(
        db, FILTERS, a, sid, {"filters": None, "title_words": ["cook"], "active": False}
    )
    assert (changed["filters"], changed["title_words"], changed["active"]) == ({}, ["cook"], False)
    again = await update_saved(db, FILTERS, a, sid, {"active": None, "inapp_enabled": True})
    assert (again["active"], again["inapp_enabled"], again["title_words"]) == (
        False,
        True,
        ["cook"],
    )
    with pytest.raises(ValidationFailed):
        await update_saved(db, FILTERS, a, sid, {"title_words": []})
    for user, saved_id in ((b, sid), (a, sid + 1000), (a, 10**20)):
        with pytest.raises(NotFound):
            await update_saved(db, FILTERS, user, saved_id, {"active": True})
        with pytest.raises(NotFound):
            await delete_saved(db, user, saved_id)
    assert await list_saved(db, b) == []
    await delete_saved(db, a, sid)
    assert await list_saved(db, a) == []
    async with db.read() as s:
        assert await s.scalar(select(func.count()).select_from(SavedSearch)) == 0


async def test_a_search_with_nothing_to_match_is_skipped(
    alerts: Alerts, mailer: FakeMailer
) -> None:
    now = alerts.clock.now()
    uid = await mk_user(alerts.db)
    await mk_saved(alerts.db, uid, now - timedelta(days=1))  # no filter and no word
    await add_listing(alerts.db, await mk_site(alerts.db), "j1", "Dev", now - timedelta(hours=1))
    assert (await send_digests(alerts)).users == 0 and mailer.sent == []


async def test_two_updates_at_once_cannot_empty_a_search(
    committed: Database, clock: FixedClock
) -> None:
    uid = await mk_user(committed)
    data = {"filters": {"company": "acme"}, "title_words": ["dev"]}
    saved = await create_saved(committed, FILTERS, clock, settings(), uid, data)
    waiting = text(
        "SELECT count(*) FROM pg_stat_activity "
        "WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )
    async with committed.session() as holder, holder.begin():
        await holder.execute(select(SavedSearch).with_for_update())
        updates = [
            asyncio.create_task(update_saved(committed, FILTERS, uid, saved["id"], change))
            for change in ({"filters": None}, {"title_words": []})
        ]
        async with asyncio.timeout(10):  # until both wait on the row
            while True:
                async with committed.read() as s:
                    if await s.scalar(waiting) == 2:
                        break
                await asyncio.sleep(0.01)
    results = await asyncio.gather(*updates, return_exceptions=True)
    assert sorted(type(r).__name__ for r in results) == ["ValidationFailed", "dict"]
    (left,) = await list_saved(committed, uid)
    assert left["filters"] or left["title_words"]


async def test_notification_status(alerts: Alerts, clock: FixedClock) -> None:
    db, config = alerts.db, alerts.settings
    uid = await mk_user(db)
    st = await notification_status(db, clock, config, uid)
    assert (st["enrolled"], st["next_digest_at"], st["last_digest"]) == (False, None, None)
    await create_saved(db, FILTERS, clock, config, uid, {"filters": {"company": "acme"}})
    st = await notification_status(db, clock, config, uid)
    assert st["enrolled"] and st["email_enabled"] is False
    assert st["next_digest_at"] >= clock.now()
    await send_digests(alerts, dry_run=True)
    clock.advance(hours=1)
    await send_digests(alerts, dry_run=True)
    st = await notification_status(db, clock, config, uid)
    assert st["last_digest"]["status"] == "dry_run" and st["watermark"] is None
    assert timedelta(0) <= st["next_digest_at"] - clock.now() <= timedelta(days=1)


# --- the schedule ---------------------------------------------------------------------------------


def utc(y: int, mo: int, d: int, h: int = 0, mi: int = 0) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=UTC)


@pytest.mark.parametrize(
    ("now", "last", "hour", "tz", "expected"),
    [
        (utc(2026, 1, 5, 6), None, 8, "UTC", utc(2026, 1, 5, 8)),
        (utc(2026, 1, 5, 9), date(2026, 1, 5), 8, "UTC", utc(2026, 1, 6, 8)),
        (utc(2026, 1, 5, 9), date(2026, 1, 4), 8, "UTC", utc(2026, 1, 5, 8)),
        (utc(2026, 1, 5, 6), None, 8, "Asia/Kolkata", utc(2026, 1, 5, 2, 30)),
        # 23:00 UTC on the 4th is already the 5th in Tokyo
        (utc(2026, 1, 4, 23), date(2026, 1, 5), 8, "Asia/Tokyo", utc(2026, 1, 5, 23)),
        # New York: EST before DST (UTC-5), EDT after (UTC-4)
        (utc(2026, 3, 7, 12), date(2026, 3, 7), 8, "America/New_York", utc(2026, 3, 8, 12)),
        (utc(2026, 3, 8, 15), date(2026, 3, 8), 8, "America/New_York", utc(2026, 3, 9, 12)),
        # nonexistent local 02:00 on spring-forward day still yields one instant that day
        (utc(2026, 3, 8, 6), None, 2, "America/New_York", utc(2026, 3, 8, 7)),
    ],
)
def test_next_run_at(
    now: datetime, last: date | None, hour: int, tz: str, expected: datetime
) -> None:
    assert next_run_at(now, last, hour, tz) == expected


@pytest.mark.parametrize(
    ("now", "last", "tz", "expected"),
    [
        (utc(2026, 1, 5, 7, 59), None, "UTC", False),
        (utc(2026, 1, 5, 8), None, "UTC", True),
        (utc(2026, 1, 5, 20), date(2026, 1, 5), "UTC", False),
        # host slept through yesterday's and today's early slot: runs on wake
        (utc(2026, 1, 5, 15), date(2026, 1, 3), "UTC", True),
        (utc(2026, 1, 5, 2, 29), date(2026, 1, 4), "Asia/Kolkata", False),
        (utc(2026, 1, 5, 2, 30), date(2026, 1, 4), "Asia/Kolkata", True),
        (utc(2026, 1, 5, 2, 30), date(2026, 1, 5), "Asia/Kolkata", False),
    ],
)
def test_should_run(now: datetime, last: date | None, tz: str, expected: bool) -> None:
    assert should_run(now, last, 8, tz) is expected


async def _loop(alerts: Alerts, clock: FixedClock, step: timedelta, n: int) -> int:
    ticks = 0

    async def sleep(_s: float) -> None:
        nonlocal ticks
        ticks += 1
        clock.advance(seconds=step.total_seconds())

    await run_loop(alerts, sleep=sleep, stop=lambda: ticks >= n)
    return ticks


async def test_loop_runs_once_per_day(
    alerts: Alerts, clock: FixedClock, mailer: FakeMailer
) -> None:
    clock.set(utc(2026, 1, 5, 6))
    await seed(alerts)
    await _loop(alerts, clock, timedelta(hours=1), 30)  # 06:00 Jan 5 -> 12:00 Jan 6
    assert len(mailer.sent) == 1


async def test_loop_runs_on_wake_after_missed_slot(
    alerts: Alerts, clock: FixedClock, mailer: FakeMailer
) -> None:
    clock.set(utc(2026, 1, 5, 15))
    await seed(alerts)
    await _loop(alerts, clock, timedelta(minutes=5), 3)
    assert len(mailer.sent) == 1


async def test_loop_restart_does_not_run_the_day_again(
    alerts: Alerts, clock: FixedClock, mailer: FakeMailer
) -> None:
    clock.set(utc(2026, 1, 5, 9))
    await seed(alerts)
    await _loop(alerts, clock, timedelta(minutes=5), 2)
    await _loop(alerts, clock, timedelta(minutes=5), 2)  # "restart": state rebuilt from the log
    assert len(mailer.sent) == 1 and len(await logs(alerts.db)) == 1


async def test_loop_retries_a_failed_person_the_next_day(db: Database, clock: FixedClock) -> None:
    mailer = PickyMailer("u@example.com")
    alerts = make_alerts(db, clock, mailer)
    clock.set(utc(2026, 1, 5, 9))
    await seed(alerts)
    await _loop(alerts, clock, timedelta(minutes=5), 3)
    assert [r.status for r in await logs(db)] == ["failed"]
    mailer.refuse = set()
    await _loop(alerts, clock, timedelta(hours=1), 30)
    assert [r.status for r in await logs(db)] == ["failed", "sent"]


async def test_loop_survives_a_crash(
    alerts: Alerts, clock: FixedClock, mailer: FakeMailer, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock.set(utc(2026, 1, 5, 9))
    await seed(alerts)
    ready = mailer.ensure_ready
    calls = 0

    def flaky() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("boom")
        ready()

    monkeypatch.setattr(mailer, "ensure_ready", flaky)
    await _loop(alerts, clock, timedelta(minutes=5), 3)
    assert len(mailer.sent) == 1


async def test_loop_email_disabled_logs_once_and_continues(
    alerts: Alerts, clock: FixedClock, mailer: FakeMailer, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="lynx.alerts")
    mailer.enabled = False
    clock.set(utc(2026, 1, 5, 9))
    await seed(alerts)
    assert await _loop(alerts, clock, timedelta(minutes=5), 5) == 5
    assert mailer.sent == []
    events = [r.lynx[1] for r in caplog.records if hasattr(r, "lynx")]
    assert events.count("digest.skipped") == 1


def test_the_default_template_needs_its_link_column_in_the_matches() -> None:
    with pytest.raises(ValueError, match="link"):
        plain_template(SEARCH, url="link")
    mail = plain_template(SEARCH, url=None)(
        [{"title": "Dev", "url": "https://x.test"}], 1, "http://a"
    )
    assert "x.test" not in mail.text + mail.html


# --- settings and SMTP ----------------------------------------------------------------------------


def test_setting_defaults() -> None:
    s = settings()
    assert (s.email_enabled, s.smtp_port, s.smtp_starttls, s.smtp_from) == (
        False,
        587,
        True,
        "lynx@localhost",
    )
    assert (s.digest_hour, s.digest_tz, s.digest_poll_s, s.digest_max_records) == (
        8,
        "UTC",
        60.0,
        200,
    )


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("digest_tz", "Mars/Olympus", "time zone"),
        ("digest_tz", "", "time zone"),
        ("digest_tz", "../UTC", "time zone"),
        ("digest_tz", "Asia", "time zone"),
        ("digest_hour", 24, "digest_hour"),
        ("digest_hour", -1, "digest_hour"),
        ("smtp_from", "a@x.com\nBcc: b@y.com", "one line"),
    ],
)
def test_bad_settings_are_named(field: str, value: Any, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        settings(**{field: value})


async def test_smtp_mailer_needs_enabling_and_a_host() -> None:
    with pytest.raises(EmailDisabledError, match="EMAIL_ENABLED"):
        SmtpMailer(settings(smtp_host="h")).ensure_ready()
    with pytest.raises(EmailDisabledError, match="SMTP_HOST"):
        await SmtpMailer(settings(email_enabled=True)).send(EmailMessage())


async def test_smtp_mailer_verifies_tls_and_logs_in(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, Any]] = []

    class Stub:
        def __init__(self, host: str, port: int, timeout: float) -> None:
            calls.append(("connect", (host, port, timeout)))

        def __enter__(self) -> Stub:
            return self

        def __exit__(self, *_exc: object) -> None:
            raise smtplib.SMTPResponseException(421, b"bye")  # after the mail is accepted

        def starttls(self, *, context: ssl.SSLContext) -> None:
            calls.append(("tls", (context.verify_mode, context.check_hostname)))

        def login(self, user: str, password: str) -> None:
            calls.append(("login", (user, password)))

        def send_message(self, msg: EmailMessage) -> None:
            calls.append(("send", msg["To"]))

    monkeypatch.setattr(smtplib, "SMTP", Stub)
    config = settings(
        email_enabled=True, smtp_host="mail.test", smtp_user="me", smtp_password=SecretStr("pw")
    )
    await send_test_email(SmtpMailer(config), config, "x@example.com")
    assert calls == [
        ("connect", ("mail.test", 587, 30)),
        ("tls", (ssl.CERT_REQUIRED, True)),
        ("login", ("me", "pw")),
        ("send", "x@example.com"),
    ]
    assert "pw" not in repr(config.smtp_password)


def test_importing_deps_registers_no_alert_tables() -> None:
    code = (
        "import lynxlib.deps, lynxlib.alerts, lynxlib.db as d\n"
        "assert not {'saved_searches', 'digest_log'} & set(d.Base.metadata.tables)\n"
        "assert 'digest_hour' in lynxlib.deps.Settings.model_fields\n"
    )
    subprocess.run([sys.executable, "-c", code], cwd=ROOT, check=True, timeout=120)
