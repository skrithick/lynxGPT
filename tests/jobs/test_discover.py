"""Turning lists of careers URLs into boards."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

import jobs.discover as module
from jobs.discover import discover, display_name, identity, read_urls
from jobs.registry import BoardRow
from jobs.settings import JobSettings
from lynxlib.fetch import HttpError

JOBS = {"Acme": 3, "Empty": 0, "BigStaffing": 900, "Small": 1}


@pytest.fixture(autouse=True)
def _platform(monkeypatch: pytest.MonkeyPatch) -> None:
    def detect(url: str) -> tuple[str, dict[str, Any]] | None:
        host, _, name = url.removeprefix("https://").partition("/")
        return (host, {"company": name}) if host == "smartrecruiters" else None

    async def probe(_platform: str, config: dict[str, Any], _http: object) -> int:
        if config["company"] not in JOBS:
            raise HttpError("HTTP 404", 404)
        return JOBS[config["company"]]

    monkeypatch.setattr(module, "detect", detect)
    monkeypatch.setattr(module, "probe", probe)


async def test_only_new_boards_with_jobs_in_india_are_added() -> None:
    names = ["Acme", "acme", "Listed", "Empty", "Gone", "BigStaffing", "Small"]
    urls = [f"https://smartrecruiters/{n}" for n in names] + ["https://other.com/x"]
    listed = [
        BoardRow("listed", "Listed", "https://x.com", "smartrecruiters", {"company": "Listed"}),
        BoardRow("small", "Small", "https://small.com"),
    ]
    found = await discover(urls, listed, cast(Any, None), JobSettings())
    assert [(r.slug, r.company) for r in found.rows] == [
        ("acme", "Acme"),
        ("small-smartrecruiters", "Small"),
    ]
    assert found.skipped == {
        "already listed": 2,
        "not a known platform": 1,
        "no jobs in India": 1,
        "agency": 1,
        "unreadable": 1,
    }


def test_a_filter_does_not_make_another_board() -> None:
    a = {"host": "A.wd1.x.com", "tenant": "a", "site": "Ext", "country": "India"}
    b = {"host": "a.wd1.x.com", "tenant": "a", "site": "ext", "facets": {"l": ["1"]}}
    assert identity("workday", a) == identity("workday", b)


def test_names_are_readable() -> None:
    assert display_name("smartrecruiters", {"company": "AcmeLabsIndia2"}, "") == "Acme Labs India2"
    assert display_name("lever", {"company": "tala-health"}, "") == "Tala Health"


def test_urls_come_from_files_and_folders(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("https://a.com\nnot a url\n\nhttps://b.com\n", "utf-8")
    (tmp_path / "b.txt").write_text("https://a.com\n", "utf-8")
    (tmp_path / "_report.csv").write_text("https://no.com\n", "utf-8")
    assert read_urls([tmp_path]) == ["https://a.com", "https://b.com"]
