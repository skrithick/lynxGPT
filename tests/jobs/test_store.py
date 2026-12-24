"""Batched saving, against a real Postgres."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import event, func, select, update

from jobs.claude_queue import approve, list_sites
from jobs.models import Job, JobChange, JobSite, JobText
from jobs.normalize import CleanJob, clean_record
from jobs.settings import JobSettings
from jobs.store import BoardResult, BoardState, load_known, prune, save_results
from lynxlib.core.clock import FixedClock
from lynxlib.db import Database
from lynxlib.registry.models import Site
from lynxlib.scripts.models import ScrapeRun

NOW = datetime(2026, 12, 23, 6, tzinfo=UTC)
SETTINGS = JobSettings(jobs_detail_refresh_days=1000, jobs_misses_to_remove=2)


async def board(db: Database, slug: str = "acme") -> BoardState:
    async with db.session() as s, s.begin():
        row = Site(slug=slug, name=slug.title(), url=f"https://{slug}.com", status="active")
        s.add(row)
        await s.flush()
        s.add(JobSite(site_id=row.id))
        return BoardState(row.id, slug, row.name, row.url)


def job(slug: str, n: int, body: str | None = "Build things", **raw: Any) -> CleanJob:
    record = {"title": f"Engineer {n}", "url": f"https://{slug}.com/{n}", "ats_id": str(n)}
    record |= {"location": "Pune, India", "description": body} | raw
    return clean_record(record, board_key=slug, company=slug.title(), now=NOW, max_age_days=365)


def result(b: BoardState, jobs: Sequence[CleanJob], **kw: Any) -> BoardResult:
    values = {"status": "ok", "method": "api", "started_at": NOW, "finished_at": NOW, **kw}
    return BoardResult(board=b, jobs=list(jobs), **values)


async def scalar(db: Database, query: Any) -> Any:
    async with db.read() as s:
        return await s.scalar(query)


async def test_a_batch_of_boards_is_saved_and_counted(db: Database) -> None:
    a, b = await board(db, "a"), await board(db, "b")
    first = result(a, [job("a", 1), job("a", 2)])
    second = result(b, [job("b", 1, "Other text")])
    await save_results(db, [first, second], SETTINGS, NOW)
    assert (first.added, second.added) == (2, 1)
    assert await scalar(db, select(func.count()).select_from(Job)) == 3
    assert await scalar(db, select(func.count()).select_from(JobText)) == 2  # one is shared
    assert await scalar(db, select(func.sum(ScrapeRun.records_total))) == 3
    row = await scalar(db, select(Site.next_run_at).where(Site.id == a.id))
    assert row == NOW + timedelta(hours=24)


async def test_statements_do_not_grow_with_the_batch(db: Database) -> None:
    boards = [await board(db, f"b{n}") for n in range(6)]
    counts = []
    async with db.session() as s:
        engine = (await s.connection()).sync_connection
    for size in (1, 5):
        seen: list[str] = []

        def note(_c: Any, _cur: Any, sql: str, *_: Any, seen: list[str] = seen) -> None:
            if not sql.startswith(("SAVEPOINT", "RELEASE")):
                seen.append(sql)

        event.listen(engine, "before_cursor_execute", note)
        batch = [
            result(boards.pop(), [job(f"x{size}{i}", n) for n in range(9)]) for i in range(size)
        ]
        await save_results(db, batch, SETTINGS, NOW)
        event.remove(engine, "before_cursor_execute", note)
        counts.append(len(seen))
    assert max(counts) <= 12


async def test_an_unchanged_job_is_not_written_again(db: Database) -> None:
    a = await board(db)
    await save_results(db, [result(a, [job("acme", 1)])], SETTINGS, NOW)
    later = NOW + timedelta(days=1)
    again = result(a, [job("acme", 1)])
    await save_results(db, [again], SETTINGS, later)
    assert (again.added, again.updated) == (0, 0)
    assert await scalar(db, select(Job.updated_at)) == NOW


async def test_changed_text_is_queued_for_formatting_and_missing_text_is_kept(db: Database) -> None:
    a = await board(db)
    await save_results(db, [result(a, [job("acme", 1)])], SETTINGS, NOW)
    async with db.session() as s, s.begin():
        await s.execute(update(JobText).values(state="done"))
    # the adapter skipped the detail of a job it knows, and the title changed
    skipped = result(a, [job("acme", 1, None, title="Lead")])
    await save_results(db, [skipped], SETTINGS, NOW)
    assert skipped.updated == 1
    assert await scalar(db, select(Job.text_hash)) == job("acme", 1).text_hash
    assert await scalar(db, select(JobText.state)) == "done"
    await save_results(db, [result(a, [job("acme", 1, "New text")])], SETTINGS, NOW)
    pending = await scalar(db, select(JobText.body).where(JobText.state == "pending"))
    assert pending == "New text"
    diff = await scalar(db, select(JobChange.diff).order_by(JobChange.id.desc()).limit(1))
    assert diff["description"] == {"changed": True}  # neither a text nor its hash
    assert "text_hash" not in diff


async def test_jobs_leave_after_two_misses_and_come_back(db: Database) -> None:
    a = await board(db)
    both = [job("acme", 1), job("acme", 2)]
    await save_results(db, [result(a, both)], SETTINGS, NOW)
    left = select(func.count()).select_from(Job).where(Job.is_active)
    for expected in (2, 1):
        once = result(a, both[:1])
        await save_results(db, [once], SETTINGS, NOW)
        assert await scalar(db, left) == expected
    assert once.removed == 1
    back = result(a, both)
    await save_results(db, [back], SETTINGS, NOW)
    assert await scalar(db, left) == 2
    assert await scalar(db, select(func.max(Job.miss_count))) == 0


@pytest.mark.parametrize("kw", [{"complete": False}, {"status": "failed"}])
async def test_a_partial_or_failed_run_removes_nothing(db: Database, kw: dict[str, Any]) -> None:
    a = await board(db)
    await save_results(db, [result(a, [job("acme", 1)])], SETTINGS, NOW)
    for _ in range(3):
        await save_results(db, [result(a, [], **kw)], SETTINGS, NOW)
    assert await scalar(db, select(Job.miss_count)) == 0


async def test_a_site_nothing_can_read_waits_for_one_decision(db: Database) -> None:
    a = await board(db)
    lost = result(a, [], status="forfeited", method=None, reason="html: x", needs_claude=True)

    async def state() -> list[str]:
        counts = (await list_sites(db, "waiting"))["counts"]
        return [name for name, n in counts.items() if n]

    await save_results(db, [lost], SETTINGS, NOW)
    assert await state() == ["waiting"]
    await save_results(db, [lost], SETTINGS, NOW)
    assert await state() == ["waiting"]
    assert await approve(db, None, FixedClock(NOW)) == 1
    await save_results(db, [lost], SETTINGS, NOW)  # a run that began earlier changes nothing
    assert await state() == ["approved"]
    async with db.session() as s, s.begin():
        await s.execute(update(JobSite).values(claude_state="done"))
    await save_results(db, [lost], SETTINGS, NOW)
    assert await state() == ["done"]
    a.script = "broken"  # Claude's scraper itself stopped working: ask again
    await save_results(db, [lost], SETTINGS, NOW)
    assert await state() == ["waiting"]
    await save_results(db, [result(a, [job("acme", 1)], method="html")], SETTINGS, NOW)
    assert await state() == []


async def test_a_setting_sends_failed_sites_without_asking(db: Database) -> None:
    lost = result(await board(db), [], status="forfeited", method=None, needs_claude=True)
    await save_results(db, [lost], JobSettings(jobs_claude_auto_send=True), NOW)
    assert await scalar(db, select(JobSite.claude_state)) == "approved"


async def test_failures_in_a_row_wait_longer(db: Database) -> None:
    a = await board(db)
    a.fail_streak = 2
    await save_results(db, [result(a, [], status="failed", reason="html: no jobs")], SETTINGS, NOW)
    assert await scalar(db, select(Site.next_run_at)) == NOW + timedelta(hours=96)


async def test_known_jobs_are_those_with_a_text_not_due_for_another_look(db: Database) -> None:
    a = await board(db)
    await save_results(db, [result(a, [job("acme", 1), job("acme", 2, None)])], SETTINGS, NOW)
    assert await load_known(db, [a.id], NOW, SETTINGS) == {a.id: {"1"}}
    always = JobSettings(jobs_detail_refresh_days=1)
    assert await load_known(db, [a.id], NOW, always) == {a.id: {"1"}}  # read just now
    assert await load_known(db, [a.id], NOW + timedelta(days=1), always) == {}


async def test_a_job_whose_page_is_empty_is_not_read_again(db: Database) -> None:
    a = await board(db)
    unread, empty = job("acme", 1, None), replace(job("acme", 2, None), no_text=True)
    await save_results(db, [result(a, [unread, empty])], SETTINGS, NOW)
    assert await load_known(db, [a.id], NOW, SETTINGS) == {a.id: {"2"}}
    # Found empty only on a later run; and seen in a list, which says nothing about its text.
    await save_results(db, [result(a, [replace(unread, no_text=True)])], SETTINGS, NOW)
    await save_results(db, [result(a, [job("acme", 2, None)])], SETTINGS, NOW)
    assert await load_known(db, [a.id], NOW, SETTINGS) == {a.id: {"1", "2"}}
    await save_results(db, [result(a, [job("acme", 2)])], SETTINGS, NOW)
    assert await scalar(db, select(Job.no_text).where(Job.ats_id == "2")) is False


async def test_prune_deletes_only_what_is_old_and_unused(db: Database) -> None:
    a = await board(db)
    await save_results(db, [result(a, [job("acme", 1), job("acme", 2, "Two")])], SETTINGS, NOW)
    async with db.session() as s, s.begin():
        await s.execute(
            update(Job).where(Job.ats_id == "2").values(removed_at=NOW, is_active=False)
        )
    early = await prune(db, SETTINGS, NOW + timedelta(days=20))
    assert early == {"jobs": 0, "texts": 0, "runs": 0, "changes": 0}
    late = await prune(db, SETTINGS, NOW + timedelta(days=31))
    assert late == {"jobs": 1, "texts": 1, "runs": 1, "changes": 1}
