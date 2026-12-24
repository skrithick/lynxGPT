"""The boards file and the claiming of due boards."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, text, update

from jobs.models import JobChange, JobSite
from jobs.registry import DISMISSED, BoardRow, claim_boards, read_boards, sync_boards, write_boards
from lynxlib.core.errors import UsageError
from lynxlib.db import Database
from lynxlib.registry.models import Site
from lynxlib.scripts.models import ScraperVersion

NOW = datetime(2026, 12, 23, 6, tzinfo=UTC)
ROWS = [BoardRow("a", "A", "https://a.com"), BoardRow("b", "B", "https://b.com")]


def test_the_file_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "boards.csv"
    rows = [BoardRow("x", 'X, "Y"', "https://x.com", "lever", {"company": "x"}), *ROWS]
    write_boards(path, rows)
    assert read_boards(path) == sorted(rows, key=lambda r: r.slug)


@pytest.mark.parametrize(
    "line",
    [
        "a,,https://a.com,,",
        "a,A,ftp://a.com,,",
        "a,A,https://a.com,nope,",
        "a,A,https://a.com,,[1]",
    ],
)
def test_a_bad_row_stops_the_import(tmp_path: Path, line: str) -> None:
    path = tmp_path / "boards.csv"
    path.write_text(f"slug,company,url,platform,config\n{line}\n", encoding="utf-8")
    with pytest.raises(UsageError, match="line 2"):
        read_boards(path)


async def test_a_board_that_left_the_file_is_disabled_and_can_return(db: Database) -> None:
    await sync_boards(db, ROWS)
    await sync_boards(db, ROWS[:1])
    assert [b.slug for b in await claim_boards(db, NOW, 10)] == ["a"]
    await sync_boards(db, ROWS)
    assert [b.slug for b in await claim_boards(db, NOW, 10)] == ["b"]


async def test_the_jobs_of_a_board_that_left_the_file_leave_the_search(db: Database) -> None:
    await sync_boards(db, ROWS)
    async with db.session() as s, s.begin():
        await s.execute(
            text(
                "INSERT INTO jobs (id, site_id, title, company, url, content_hash,"
                " first_seen_at, last_seen_at, updated_at)"
                " SELECT slug, id, 't', 'c', 'https://x.com', 'h', :old, :old, :old FROM sites"
            ),
            {"old": NOW},
        )
    await sync_boards(db, ROWS[:1])
    async with db.read() as s:
        rows = await s.execute(
            text("SELECT id, is_active AND removed_at IS NULL, updated_at > :old FROM jobs"),
            {"old": NOW},
        )
        found = {r[0]: (r[1], r[2]) for r in rows}
        logged = [(c.record_id, c.kind) for c in await s.scalars(select(JobChange))]
    assert found == {"a": (True, False), "b": (False, True)}
    assert logged == [("b", "removed")]


async def test_a_dismissed_site_stays_off_whatever_its_address(db: Database) -> None:
    await sync_boards(db, ROWS)
    async with db.session() as s, s.begin():
        await s.execute(update(JobSite).values(note=DISMISSED))
        await s.execute(update(Site).values(status="disabled"))
    await sync_boards(db, [BoardRow("a", "A", "https://new.a.com"), ROWS[1]])
    async with db.read() as s:
        rows = await s.execute(select(Site.url, Site.status).order_by(Site.slug))
        assert [tuple(r) for r in rows] == [
            ("https://new.a.com", "disabled"),
            ("https://b.com", "disabled"),
        ]


async def test_a_platform_found_by_a_run_survives_an_import(db: Database) -> None:
    await sync_boards(db, ROWS)
    async with db.session() as s, s.begin():
        await s.execute(update(JobSite).values(platform="lever", config={"company": "a"}))
    await sync_boards(db, ROWS)
    async with db.read() as s:
        assert set(await s.scalars(select(JobSite.platform))) == {"lever"}


async def test_a_claimed_board_is_not_taken_twice_until_its_lease_ends(db: Database) -> None:
    await sync_boards(db, ROWS)
    async with db.session() as s, s.begin():
        b = await s.scalar(select(Site.id).where(Site.slug == "b"))
        s.add(ScraperVersion(site_id=b, version=1, status="accepted", strategy="api", source="x"))
    first = await claim_boards(db, NOW, 1)
    second = await claim_boards(db, NOW, 10)
    assert [b.slug for b in first + second] == ["a", "b"]
    assert second[0].script == "x"
    assert await claim_boards(db, NOW, 10) == []
    assert len(await claim_boards(db, NOW, 10, ["a", "missing"])) == 1  # asked for by name
    assert len(await claim_boards(db, NOW + timedelta(hours=4), 10)) == 2
