"""The sync from Postgres: what is fetched, merged, renamed, removed and rebuilt."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from index_example import find
from sqlalchemy import delete, insert, update

from jobs.index import company_key, salary_text, sync_index, yearly
from jobs.models import Job, JobLabel, JobText
from jobs.query import JOBS, get_job
from jobs.settings import JobSettings
from lynxlib.core.clock import SystemClock
from lynxlib.db import Database
from lynxlib.registry.models import Site
from lynxlib.search import local_sync as index_module
from lynxlib.search.local import LocalIndex, current_file

NOW = datetime.now(UTC)
CLOCK = SystemClock()


@pytest.fixture
def settings(tmp_path: Path) -> JobSettings:
    return JobSettings(_env_file=None, jobs_index_path=tmp_path / "index.sqlite")


@pytest.fixture
def reader(settings: JobSettings) -> Iterator[LocalIndex]:
    reader = LocalIndex(settings.jobs_index_path, JOBS, CLOCK)
    yield reader
    reader.close()


@pytest.fixture
async def pg(db: Database) -> Database:
    async with db.session() as s, s.begin():
        for n, (slug, company) in enumerate([("acme", "Acme"), ("hcbt", "Hcbt")], 1):
            await s.execute(insert(Site).values(id=n, slug=slug, name=company, url="https://x"))
    return db


async def run(db: Database, *statements: Any) -> None:
    async with db.session() as s, s.begin():
        for statement in statements:
            await s.execute(statement)


def text_row(hash: str, body: str = "## Role\nWork.", **over: Any) -> Any:
    done = {"state": "done", "formatted_at": NOW - timedelta(hours=2), "quality": "good"}
    return insert(JobText).values(
        **{"hash": hash, "body": body, "created_at": NOW - timedelta(days=1), **done, **over}
    )


def label(kind: str, raw: str, **answer: Any) -> Any:
    return insert(JobLabel).values(kind=kind, raw=raw, answer=answer, created_at=NOW)


def raw_row(hash: str, body: str) -> Any:
    return insert(JobText).values(hash=hash, body=body)


def job_row(id: str, title: str = "Java Developer", text: str | None = None, **over: Any) -> Any:
    at = NOW - timedelta(hours=3)
    values = {
        "id": id, "site_id": 1, "title": title, "company": "Acme", "text_hash": text,
        "url": f"https://jobs.example.com/{id}", "location": "Pune", "content_hash": "x",
        "first_seen_at": at, "last_seen_at": at, "updated_at": at,
    }  # fmt: skip
    return insert(Job).values(**{**values, **over})


async def items(db: Database, settings: JobSettings, reader: LocalIndex, **params: Any) -> Any:
    await sync_index(db, settings, CLOCK)
    reader.refresh()
    return find(reader, limit=100, **params).items


async def test_what_the_model_read_decides_and_the_sites_pay_fills_a_gap(
    pg: Database, settings: JobSettings, reader: LocalIndex
) -> None:
    read: dict[str, Any] = {
        "job_type": "contract", "work_mode": "hybrid", "experience_min": Decimal("1.5"),
        "category": "Software", "skills": ["Java"], "fresher": True,
    }  # fmt: skip
    pay = {"salary_max": Decimal(500000), "salary_currency": "INR", "salary_period": "year"}
    site = {"job_type": "Full time", "experience_level": "3-5 years",
            "salary_min": Decimal(600000), "salary_max": Decimal(900000),
            "salary_currency": "INR", "salary_period": "year"}  # fmt: skip
    await run(
        pg,
        text_row("t1", **read, **pay),
        text_row("t2", **read),
        job_row("a", "Java Developer - Pune", text="t1", **site),
        job_row("b", "Java Developer_0412", text="t2", **site),
        job_row("c", "Python Developer", text="t1"),
        label("title", "Java Developer - Pune", title="Java Developer", level="Senior"),
        label("title", "Java Developer_0412", title="Java Developer", level="Senior"),
    )
    a, b, c = (i for _, i in sorted((i["id"], i) for i in await items(pg, settings, reader)))
    assert (a["title"], a["job_type"], a["experience_min"]) == ("Java Developer", "contract", 1.5)
    assert (a["work_mode"], a["salary_text"], a["fresher"]) == ("hybrid", "up to ₹5 LPA", True)
    assert b["salary_text"] == "₹6–9 LPA"
    assert c["title"] == "Python Developer"  # not read yet: as the site has it
    assert {i["id"] for i in find(reader, level="Senior").items} == {"a", "b"}


async def test_labels_give_the_place_day_employer_and_title(
    pg: Database, settings: JobSettings, reader: LocalIndex
) -> None:
    await run(
        pg,
        job_row("a", "Baker_0412", location="BLR - Tower B; Remote", company="ACME LTD",
                posted_text="30+ days ago"),
        job_row("b", "Cook", location="India", posted_text="Urgent"),
        label("posted", "Urgent"),
    )  # fmt: skip
    before = {i["id"]: i for i in await items(pg, settings, reader)}
    assert (before["a"]["title"], before["a"]["posted_at"]) == ("Baker_0412", None)
    # The answers come later: the job is made again.
    await run(
        pg,
        label("location", "BLR - Tower B; Remote", places=[["Bangalore", "Karnataka"]]),
        label("location", "India", places=[]),
        label("posted", "30+ days ago", days=30, more=True),
        label("company", "ACME LTD", name="Acme"),
        label("title", "Baker_0412", title="Baker", level=None),
    )
    found = {i["id"]: i for i in await items(pg, settings, reader)}
    a, b = found["a"], found["b"]
    assert (a["title"], a["company"], a["cities"]) == ("Baker", "Acme", ["Bengaluru"])
    assert a["location"] == "Bangalore, Karnataka"
    day = (NOW - timedelta(hours=3)).date() - timedelta(days=30)
    assert (a["posted_at"][:10], a["posted_or_older"]) == (day.isoformat(), True)
    assert (b["location"], b["cities"], b["posted_at"]) == ("India", [], None)
    assert [i["id"] for i in find(reader, location="karnataka").items] == ["a"]


async def test_only_the_same_job_in_the_same_place_is_merged(
    pg: Database, settings: JobSettings, reader: LocalIndex
) -> None:
    await run(
        pg,
        text_row("t1", "One text."),
        text_row("t2", "Another text."),
        *(label("location", raw, places=[["Pune", "Maharashtra"]]) for raw in ("Pune", "PUNE 2")),
        label("title", "JAVA DEVELOPER (Pune)", title="JAVA DEVELOPER"),
        job_row("a", text="t1", location="Pune"),
        job_row("b", "JAVA DEVELOPER (Pune)", text="t1", location="PUNE 2", site_id=2,
                company="ACME Pvt. Ltd."),
        job_row("elsewhere", text="t1", location="Bangalore"),
        job_row("another-text", text="t2", location="Pune"),
        job_row("other-company", text="t1", location="Pune", company="Zeta"),
        job_row("other-title", "Java Architect", text="t1"),
    )  # fmt: skip
    found = {i["id"] for i in await items(pg, settings, reader)}
    assert found == {"b", "elsewhere", "another-text", "other-company", "other-title"}
    # A link to any of the postings leads to the job, and either board finds it.
    assert get_job(reader, "a")["id"] == "b"
    assert [i["id"] for i in find(reader, site="hcbt").items] == ["b"]
    # One of them goes: the other stays.
    gone = {"is_active": False, "removed_at": NOW, "updated_at": NOW}
    await run(pg, update(Job).where(Job.id == "b").values(**gone))
    assert {i["id"] for i in await items(pg, settings, reader)} == found - {"b"} | {"a"}


async def test_a_tenant_code_gives_way_to_the_name_in_the_texts(
    pg: Database, settings: JobSettings, reader: LocalIndex
) -> None:
    names = ["Honeywell", "Honeywell", "Honeywell International", "Honeywell"]
    await run(
        pg,
        *(text_row(f"t{n}", f"Text {n}", company=name) for n, name in enumerate(names)),
        *(job_row(f"j{n}", f"Engineer {n}x", text=f"t{n}", site_id=2, company="Hcbt")
          for n in range(4)),
        job_row("no-text", "Technician", site_id=2, company="Hcbt"),
        # One posting of a staffing board that names a client changes nothing.
        text_row("client", company="Amazon"),
        job_row("staffing", "Packer", text="client"),
    )  # fmt: skip
    found = await items(pg, settings, reader)
    assert {i["company"] for i in found if i["site"] == "hcbt"} == {"Honeywell"}
    assert {i["company"] for i in found if i["site"] == "acme"} == {"Acme"}
    assert len(find(reader, q="hcbt", limit=50).items) == 5  # still found by it


async def test_a_job_shows_once_its_text_is_read(
    pg: Database, settings: JobSettings, reader: LocalIndex
) -> None:
    await run(pg, raw_row("t1", "You need 4+ years of Java."), job_row("a", text="t1"))
    assert await items(pg, settings, reader) == []
    done = {"state": "done", "body": "## New\n\nText", "formatted_at": NOW, "category": "Software",
            "quality": "good", "experience_min": 5}  # fmt: skip
    await run(pg, update(JobText).where(JobText.hash == "t1").values(**done))
    (after,) = await items(pg, settings, reader)
    assert (after["category"], after["experience_min"]) == ("Software", 5)
    assert get_job(reader, "a")["description"] == "## New\n\nText"
    await run(pg, update(JobText).values(quality="spam", formatted_at=NOW + timedelta(seconds=1)))
    assert await items(pg, settings, reader) == []


async def test_a_sync_fetches_only_what_changed(
    pg: Database, settings: JobSettings, reader: LocalIndex
) -> None:
    await run(pg, text_row("t1"), job_row("a", text="t1"), job_row("b", "Tester", text="t1"))
    first = await sync_index(pg, settings, CLOCK)
    assert (first.docs, first.changed, first.more, first.rebuilt) == (2, 2, 1, True)
    reader.refresh()
    again = await sync_index(pg, settings, CLOCK)
    assert (again.changed, again.removed, again.more, again.rebuilt) == (0, 0, 0, False)
    assert not reader.refresh()  # nothing new, so nothing is loaded
    # Written a little before the last sync but committed after it: the overlap finds it.
    late = NOW - timedelta(minutes=5)
    await run(pg, job_row("c", "Welder", text="t1", updated_at=late))
    third = await sync_index(pg, settings, CLOCK)
    assert (third.docs, third.changed, third.more) == (3, 1, 0)
    assert reader.refresh()


async def test_a_job_deleted_without_a_trace_goes_within_a_day(
    pg: Database, settings: JobSettings, reader: LocalIndex, monkeypatch: pytest.MonkeyPatch
) -> None:
    await run(pg, text_row("t1"), job_row("a", text="t1"), job_row("b", "Tester", site_id=2))
    await sync_index(pg, settings, CLOCK)
    await run(pg, delete(Site).where(Site.id == 2))
    assert len(await items(pg, settings, reader)) == 2
    monkeypatch.setattr(index_module, "RECONCILE", timedelta(seconds=-1))
    assert [i["id"] for i in await items(pg, settings, reader)] == ["a"]


async def test_a_rebuild_replaces_the_file_while_it_is_read(
    pg: Database, settings: JobSettings, reader: LocalIndex
) -> None:
    await run(pg, text_row("t1", "Kept body"), job_row("a", text="t1"))
    await sync_index(pg, settings, CLOCK)
    reader.refresh()
    old = current_file(settings.jobs_index_path)
    assert old
    with reader.use() as view:
        con = view.con
        # The body comes from the old file: Postgres is not asked for it again.
        await run(pg, update(JobText).values(body="Not fetched"))
        result = await sync_index(pg, settings, CLOCK, rebuild=True)
        assert result.rebuilt
        assert con.execute("SELECT count(*) FROM docs").fetchone() == (1,)
        assert current_file(settings.jobs_index_path) != old
        assert reader.refresh()
        assert con.execute("SELECT count(*) FROM docs").fetchone() == (1,)
    assert get_job(reader, "a")["description"] == "Kept body"
    await sync_index(pg, settings, CLOCK, rebuild=True)
    left = {f.name.partition(".")[0] for f in settings.jobs_index_path.parent.iterdir()}
    assert old.stem not in left


async def test_a_text_formatted_since_is_not_taken_from_the_old_file(
    pg: Database, settings: JobSettings, reader: LocalIndex
) -> None:
    await run(pg, raw_row("t1", "Raw"), job_row("a", text="t1"))
    await sync_index(pg, settings, CLOCK)
    done = {"state": "done", "body": "Formatted", "formatted_at": NOW, "quality": "good"}
    await run(pg, update(JobText).values(**done))
    await sync_index(pg, settings, CLOCK, rebuild=True)
    reader.refresh()
    assert get_job(reader, "a")["description"] == "Formatted"


@pytest.mark.parametrize("damage", ["garbage", "version", "age", "tables"])
async def test_an_unusable_index_is_built_anew(
    pg: Database, settings: JobSettings, reader: LocalIndex, damage: str
) -> None:
    await run(pg, text_row("t1"), job_row("a", text="t1"))
    await sync_index(pg, settings, CLOCK)
    file = current_file(settings.jobs_index_path)
    assert file
    if damage == "garbage":
        file.write_bytes(b"not a database" * 1000)
    else:
        con = sqlite3.connect(file)
        con.execute({
            "version": "UPDATE meta SET value = '0' WHERE key = 'version'",
            "age": "UPDATE meta SET value = '2020-01-01T00:00:00+00:00' WHERE key = 'synced_at'",
            "tables": "DROP TABLE meta",
        }[damage])  # fmt: skip
        con.commit()
        con.close()
    assert (await sync_index(pg, settings, CLOCK)).rebuilt
    assert len(await items(pg, settings, reader)) == 1


async def test_a_failed_rebuild_leaves_the_index_alone(
    pg: Database, settings: JobSettings, reader: LocalIndex, monkeypatch: pytest.MonkeyPatch
) -> None:
    await run(pg, job_row("a"))
    await sync_index(pg, settings, CLOCK)
    before = current_file(settings.jobs_index_path)

    def fail(*_: object) -> int:
        raise RuntimeError("stopped")

    with monkeypatch.context() as m:
        m.setattr(index_module.LocalStore, "finish", fail)
        with pytest.raises(RuntimeError, match="stopped"):
            await sync_index(pg, settings, CLOCK, rebuild=True)
        await run(pg, job_row("b", "Tester", updated_at=NOW))
        with pytest.raises(RuntimeError, match="stopped"):
            await sync_index(pg, settings, CLOCK)
    assert current_file(settings.jobs_index_path) == before
    assert not list(settings.jobs_index_path.parent.glob("*.building*"))
    # What the stopped sync had already copied is still made into a result.
    assert len(await items(pg, settings, reader)) == 2


@pytest.mark.parametrize(
    ("pay", "text"),
    [
        ((600000, 900000, "INR", "year"), "₹6–9 LPA"),
        ((450000, 450000, "INR", "year"), "₹4.5 LPA"),
        ((None, 1200000, "INR", "year"), "up to ₹12 LPA"),
        ((9000000, 12500000, "INR", "year"), "₹0.9–1.25 crore a year"),
        ((25000, 150000, "INR", "month"), "₹25,000–1,50,000 a month"),
        ((90000, None, "USD", "year"), "from USD 90,000 a year"),
        ((500, 700, None, None), "500–700"),
        ((None, None, None, None), None),
    ],
)
def test_salary_text(pay: Any, text: str | None) -> None:
    assert salary_text(*pay) == text


def test_yearly() -> None:
    assert yearly(50000, "INR", "month") == 600_000
    assert yearly(500, "INR", "hour") == 1_040_000
    assert yearly(900000, "INR", None) == 900_000
    assert yearly(90000, "USD", "year") is None
    assert yearly(12, "INR", "year") is None  # "12" was meant as lakhs, or as nothing


def test_company_key() -> None:
    assert company_key("Acme India Pvt. Ltd.") == company_key("ACME") == "acme"
    assert company_key("India Ltd") == "india ltd"
