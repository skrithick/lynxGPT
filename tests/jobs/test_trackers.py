"""Trackers: the mail of new jobs, and the daily run with an index of its own."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import insert, select

from jobs.app import Jobs
from jobs.index import sync_index
from jobs.models import Job, JobText
from jobs.operations import create_tracker
from jobs.query import FILTERS
from jobs.settings import JobSettings
from jobs.trackers import digest_mail, new_jobs, run_digests
from lynxlib.accounts.models import User
from lynxlib.alerts.digest import Alerts
from lynxlib.alerts.inbox import Inbox
from lynxlib.alerts.mail import FakeMailer
from lynxlib.alerts.models import DigestLog
from lynxlib.alerts.saved import create_saved
from lynxlib.alerts.schedule import run_loop
from lynxlib.cache import Cache
from lynxlib.core.clock import FixedClock, SystemClock
from lynxlib.db import Database
from lynxlib.deps import Deps, Settings
from lynxlib.llm.fake import FakeLLM
from lynxlib.registry.models import Site

NOW = datetime.now(UTC)


def test_the_mail() -> None:
    card = {"title": "Java  <b>Developer", "company": "A&B", "location": "Pune",
            "salary_text": "₹6–9 LPA", "url": "https://x.test/?a=1&b=2"}  # fmt: skip
    bare = {"title": "Tester", "company": "Acme", "location": None, "salary_text": None,
            "url": "javascript:alert(1)"}  # fmt: skip
    mail = digest_mail([card, bare], 5, "https://jobs.test")
    assert mail.subject == "5 new jobs for your trackers"
    assert "- Java <b>Developer\n  A&B · Pune · ₹6–9 LPA\n  https://x.test/?a=1&b=2" in mail.text
    assert "- Tester\n  Acme\nand 3 more" in mail.text
    assert '<a href="https://x.test/?a=1&amp;b=2">Java &lt;b&gt;Developer</a>' in mail.html
    assert "javascript:" not in mail.text + mail.html
    assert digest_mail([bare], 1, "").subject == "1 new job for your trackers"


async def test_new_jobs_are_mailed_once_their_text_was_read(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    at = NOW - timedelta(hours=3)
    done = {"state": "done", "formatted_at": NOW - timedelta(hours=2), "category": "Software"}
    row = {"site_id": 1, "company": "Acme", "content_hash": "x", "location": "Pune",
           "first_seen_at": at, "last_seen_at": at, "updated_at": at}  # fmt: skip
    jobs = [
        ("a", "Java Developer", "read"),
        ("b", "Java Architect", "unread"),
        ("c", "Nurse", "read"),
    ]
    async with db.session() as s, s.begin():
        await s.execute(insert(Site).values(id=1, slug="acme", name="Acme", url="https://x"))
        await s.execute(insert(JobText).values(hash="read", body="Work.", created_at=at, **done))
        await s.execute(insert(JobText).values(hash="unread", body="Work.", created_at=at))
        for id_, title, text in jobs:
            url = f"https://x.test/{id_}"
            await s.execute(insert(Job).values(id=id_, title=title, text_hash=text, url=url, **row))
        user = User(email="u@example.com", password_hash="x", created_at=NOW)
        s.add(user)
        await s.flush()
        uid = user.id
    shared = Settings(_env_file=None, digest_hour=0, app_base_url="https://jobs.test")
    data = {"filters": {"location": "pune"}, "title_words": ["java"]}
    yesterday = FixedClock(NOW - timedelta(days=1))
    await create_saved(db, FILTERS, yesterday, shared, uid, data)

    deps = Deps(shared, db, Cache.disabled(), FakeLLM(), SystemClock())
    mailer = FakeMailer()
    # 0: no sync next to the digest, as this database is one connection. The first one still runs.
    path = tmp_path / "index.sqlite"
    settings = JobSettings(_env_file=None, jobs_index_path=path, jobs_index_sync_s=0)
    ended = asyncio.Event()

    async def rest(_: float) -> None:
        ended.set()

    async def one_day(alerts: Alerts) -> None:
        await run_loop(alerts, stop=ended.is_set, sleep=rest)
        await asyncio.Event().wait()

    monkeypatch.setattr("jobs.trackers.run_loop", one_day)
    task = asyncio.create_task(run_digests(deps, settings, mailer=mailer))
    try:
        await asyncio.wait_for(ended.wait(), 30)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert [m["Subject"] for m in mailer.sent] == ["1 new job for your trackers"]
    async with db.read() as s:
        assert (await s.scalars(select(DigestLog.record_ids))).all() == [["a"]]


async def test_a_new_job_is_notified_on_the_website(db: Database, tmp_path: Path) -> None:
    at = NOW - timedelta(hours=1)
    row = {"site_id": 1, "company": "Acme  Ltd", "content_hash": "x", "location": "Pune",
           "first_seen_at": at, "last_seen_at": at, "updated_at": at}  # fmt: skip
    async with db.session() as s, s.begin():
        await s.execute(insert(Site).values(id=1, slug="acme", name="Acme", url="https://x"))
        for id_, title in (("a", "Java Developer"), ("b", "Nurse")):
            url = f"https://x.test/{id_}"
            await s.execute(insert(Job).values(id=id_, title=title, url=url, **row))
        user = User(email="u@example.com", password_hash="x", created_at=at - timedelta(days=9))
        s.add(user)
        await s.flush()
        uid = user.id
    shared = Settings(_env_file=None)
    path = tmp_path / "index.sqlite"
    settings = JobSettings(_env_file=None, jobs_index_path=path, jobs_index_sync_s=0)
    before = FixedClock(at - timedelta(days=1))
    app = Jobs(Deps(shared, db, Cache.disabled(), FakeLLM(), before), settings)
    # Its mail is off: the website is told all the same.
    tracker = {"role_keywords": ["java"], "email_enabled": False}
    assert (await create_tracker(app, uid, tracker))["inapp_enabled"] is True
    await sync_index(db, settings, FixedClock(NOW))
    app.index.refresh()
    try:
        inbox = Inbox(db, FixedClock(NOW), {"jobs": new_jobs(app)})
        found = await inbox.list(uid)
    finally:
        app.index.close()
    assert [(e.id, e.title, e.detail) for e in found.items] == [
        ("a", "Java Developer", "Acme Ltd, Pune")
    ]
    assert (found.unread, found.missing) == (1, [])
