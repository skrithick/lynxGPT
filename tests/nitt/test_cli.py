"""The `lynx nitt` commands: their arguments, what they print and how they exit."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from ingest_fakes import World
from sqlalchemy.exc import OperationalError

from lynxlib import cli as lynx
from lynxlib.core.errors import Conflict, ExitCode, LLMDisabledError, LLMQuotaError
from lynxlib.db import Database
from nitt import cli, operations
from nitt.app import Nitt
from nitt.ingest import IngestSummary, SiteIngestSummary
from nitt.models import SitePage


@pytest.fixture
def world(db: Database, tmp_path: Path) -> World:
    return World(db, tmp_path)


async def run(world: World, *argv: str) -> int:
    @contextlib.asynccontextmanager
    async def connect() -> AsyncIterator[Nitt]:
        yield world.nitt()

    return await lynx.run_cli(["nitt", *argv], [partial(cli.register, connect=connect)])


class Calls:
    """Stands in for the operations, noting what each command asked for."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.made: list[tuple[str, dict[str, Any]]] = []
        self.fail: BaseException | None = None
        self.failed = 0
        self.pages = SiteIngestSummary(scraped=1, unchanged=2, skipped=3, failed=0)
        self.notices = IngestSummary(new=4, changed=5, unchanged=6, failed=0)
        self.changed = 3
        self.flushed = operations.FlushSummary(tables_cleared=["notice"], objects_removed=4)
        for name in ("crawl", "update_site", "update_notices", "refresh", "flush", "reembed"):
            monkeypatch.setattr(operations, name, partial(self.call, name))

    async def call(self, name: str, nitt: Nitt, **kw: Any) -> Any:
        self.made.append((name, kw))
        if self.fail:
            raise self.fail
        crawl = operations.CrawlSummary(pages_found=12)
        pages = self.pages.model_copy(update={"failed": self.failed or self.pages.failed})
        notices = self.notices.model_copy(update={"failed": self.failed or self.notices.failed})
        return {
            "crawl": crawl,
            "update_site": pages,
            "update_notices": notices,
            "refresh": operations.RefreshSummary(crawl=crawl, pages=pages, notices=notices),
            "flush": self.flushed,
            "reembed": self.changed,
        }[name]


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> Calls:
    return Calls(monkeypatch)


@pytest.mark.parametrize(
    ("argv", "made"),
    [
        ("crawl", ("crawl", {"max_pages": None})),
        ("crawl --max-pages 5", ("crawl", {"max_pages": 5})),
        ("ingest-site", ("update_site", {"max_new": None, "redo_scans": False})),
        (
            "ingest-site --max-pages 5 --redo-scans",
            ("update_site", {"max_new": 5, "redo_scans": True}),
        ),
        ("ingest-notices", ("update_notices", {"redo_scans": False})),
        ("ingest-notices --redo-scans", ("update_notices", {"redo_scans": True})),
        ("refresh", ("refresh", {"max_pages": None, "redo_scans": False})),
        ("refresh --max-pages 2 --redo-scans", ("refresh", {"max_pages": 2, "redo_scans": True})),
        ("flush --yes", ("flush", {})),
        ("reembed", ("reembed", {})),
    ],
)
async def test_each_command_calls_its_operation(
    world: World, calls: Calls, argv: str, made: tuple[str, dict[str, Any]]
) -> None:
    assert await run(world, *argv.split()) == ExitCode.OK
    assert calls.made == [made]


@pytest.mark.parametrize(
    "argv",
    [
        "crawl --max-pages 0",
        "crawl --max-pages -3",
        "crawl --max-pages many",
        "crawl --redo-scans",
        "ingest-notices --max-pages 3",
        "flush --max-pages 3",
        "reembed --redo-scans",
        "",
    ],
)
async def test_a_wrong_argument_is_refused(world: World, calls: Calls, argv: str) -> None:
    assert await run(world, *argv.split()) == ExitCode.USAGE
    assert calls.made == []


async def test_the_summaries(
    world: World, calls: Calls, capsys: pytest.CaptureFixture[str]
) -> None:
    await run(world, "refresh")
    assert capsys.readouterr().out == (
        "Crawl: 12 pages in the sitemap\n"
        "Pages: 1 stored, 2 unchanged, 3 skipped, 0 failed\n"
        "Notices: 4 new, 5 changed, 6 unchanged, 0 failed\n"
    )
    await run(world, "reembed")
    assert capsys.readouterr().out == "Embedded 3 chunks again\n"


@pytest.mark.parametrize("command", ["ingest-site", "ingest-notices"])
async def test_failures_are_counted_and_will_be_tried_again(
    world: World, calls: Calls, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    calls.failed = 2
    assert await run(world, command) == ExitCode.OK
    assert "2 failed; the next run tries them again" in capsys.readouterr().out


def pages(scraped: int, unchanged: int, skipped: int, failed: int) -> SiteIngestSummary:
    return SiteIngestSummary(scraped=scraped, unchanged=unchanged, skipped=skipped, failed=failed)


def notices(new: int, changed: int, unchanged: int, failed: int) -> IngestSummary:
    return IngestSummary(new=new, changed=changed, unchanged=unchanged, failed=failed)


@pytest.mark.parametrize(
    ("command", "summary", "code", "line"),
    [
        ("ingest-site", pages(1, 1, 0, 2), 0, ""),  # as many handled as failed
        ("ingest-site", pages(1, 0, 9, 2), 1, "Pages: more items failed than were handled"),
        ("ingest-site", pages(0, 0, 0, 1), 1, "Pages: more items failed than were handled"),
        ("ingest-site", pages(0, 0, 0, 0), 0, ""),
        ("ingest-site", pages(0, 0, 5, 0), 0, ""),
        ("ingest-notices", notices(0, 1, 1, 2), 0, ""),
        ("ingest-notices", notices(1, 0, 0, 2), 1, "Notices: more items failed than were handled"),
        (
            "ingest-notices",
            notices(0, 0, 0, 0),
            1,
            "Notices: nothing was handled; the notice list gave no usable link",
        ),
    ],
)
async def test_a_run_that_mostly_failed_fails_the_command(
    world: World,
    calls: Calls,
    capsys: pytest.CaptureFixture[str],
    command: str,
    summary: SiteIngestSummary | IngestSummary,
    code: int,
    line: str,
) -> None:
    if isinstance(summary, SiteIngestSummary):
        calls.pages = summary
    else:
        calls.notices = summary
    assert await run(world, command) == code
    seen = capsys.readouterr()
    assert f"{summary.failed} failed" in seen.out  # the summary is printed all the same
    assert seen.err == (f"error: {line}\n" if line else "")


@pytest.mark.parametrize("step", ["pages", "notices"])
async def test_refresh_reports_every_step_then_fails(
    world: World, calls: Calls, capsys: pytest.CaptureFixture[str], step: str
) -> None:
    if step == "pages":
        calls.pages = pages(0, 0, 0, 3)
    else:
        calls.notices = notices(0, 0, 0, 0)
    assert await run(world, "refresh") == ExitCode.FAILURE
    seen = capsys.readouterr()
    assert "Crawl:" in seen.out and "Pages:" in seen.out and "Notices:" in seen.out
    assert seen.err.startswith(f"error: {step.title()}:") and seen.err.count("\n") == 1


async def test_a_flush_that_could_not_empty_the_sitemap_says_so_and_fails(
    world: World, calls: Calls, capsys: pytest.CaptureFixture[str]
) -> None:
    calls.flushed = operations.FlushSummary(
        tables_cleared=["notice"], objects_removed=4, sitemap_reset=False
    )
    assert await run(world, "flush", "--yes") == ExitCode.FAILURE
    seen = capsys.readouterr()
    assert "Emptied the tables notice." in seen.out and "4 stored files" in seen.out
    assert "sitemap could not be emptied" in seen.err


async def test_a_flush_that_left_files_says_so_and_fails(
    world: World, calls: Calls, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await run(world, "flush", "--yes") == ExitCode.OK
    out = capsys.readouterr().out
    assert "4 stored files" in out and "converted/ are kept" in out

    calls.flushed = operations.FlushSummary(
        tables_cleared=["notice"], objects_removed=None, storage_error="Storage delete failed"
    )
    assert await run(world, "flush", "--yes") == ExitCode.FAILURE
    seen = capsys.readouterr()
    assert "database is cleared" in seen.err and "Storage delete failed" in seen.err
    assert "How many stored files were deleted is not known" in seen.err
    assert "Deleted" not in seen.out


async def test_flush_without_yes_only_says_what_it_would_delete(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    async with world.db.session() as s, s.begin():
        s.add(
            SitePage(
                url="https://www.nitt.edu/a",
                title="A",
                content_type="html",
                snapshot_key="pages/a",
                content_hash="h",
                last_scraped_at=world.clock.now().replace(tzinfo=None),
            )
        )
    world.map("https://www.nitt.edu/a")
    sitemap = world.sitemap.read_bytes()
    world.llm.enabled = False  # neither a model nor storage is needed
    world.bucket.on_call = lambda: pytest.fail("storage was asked")

    assert await run(world, "flush") == ExitCode.USAGE

    out = capsys.readouterr().out
    assert "site pages: 1" in out and "notices: 0" in out and "chunks: 0" in out
    assert "converted/ are kept" in out and "--yes" in out
    assert len(await world.rows(SitePage)) == 1 and world.sitemap.read_bytes() == sitemap


@pytest.mark.parametrize(
    ("error", "code", "line"),
    [
        (Conflict("NITT update is already running"), 1, "NITT update is already running"),
        (LLMDisabledError("LLM_API_KEYS is not set"), 3, "LLM_API_KEYS is not set"),
        (
            LLMQuotaError("embedding failed: PROVIDER-WORDS"),
            1,
            "The language model is unavailable; try again later (llm_quota)",
        ),
        (
            OperationalError("SELECT 1", {}, Exception("password PROVIDER-WORDS")),
            1,
            "The database or the system failed (OperationalError)",
        ),
        (
            ConnectionRefusedError("PROVIDER-WORDS"),
            1,
            "The database or the system failed (ConnectionRefusedError)",
        ),
    ],
)
async def test_an_error_is_one_line(
    world: World,
    calls: Calls,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
    code: int,
    line: str,
) -> None:
    calls.fail = error
    assert await run(world, "ingest-site") == code
    assert capsys.readouterr().err == f"error: {line}\n"


async def test_a_stopped_reembed_says_that_the_work_is_kept(
    world: World, calls: Calls, capsys: pytest.CaptureFixture[str]
) -> None:
    calls.fail = LLMQuotaError("embedding failed: PROVIDER-WORDS")
    assert await run(world, "reembed") == ExitCode.FAILURE
    err = capsys.readouterr().err
    assert "What was already embedded again is kept" in err and "(llm_quota)" in err
    assert "PROVIDER-WORDS" not in err


async def test_the_help_of_the_options(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    async def help_of(command: str) -> str:
        assert await run(world, command, "--help") == ExitCode.OK
        return " ".join(capsys.readouterr().out.split())

    assert "notices are not limited" in await help_of("refresh")
    assert "notices are not limited" not in await help_of("ingest-site")
    for command in ("ingest-site", "ingest-notices", "refresh"):
        text = await help_of(command)
        assert "free where a conversion is stored" in text and "given-up" in text


async def test_what_is_safe_to_know_of_a_system_error_is_logged(
    world: World, calls: Calls, caplog: pytest.LogCaptureFixture
) -> None:
    class UndefinedTableError(Exception):
        pass

    driver = Exception("PROVIDER-WORDS")
    driver.__cause__ = UndefinedTableError("PROVIDER-WORDS")
    calls.fail = OperationalError("SELECT hunter2", {"p": "hunter2"}, driver)
    await run(world, "ingest-site")
    calls.fail = FileNotFoundError(2, "PROVIDER-WORDS", "data/sitemap.json")
    await run(world, "ingest-site")

    logged = [r.__dict__["lynx"] for r in caplog.records if "lynx" in r.__dict__]
    fields = [f for _, event, f in logged if event == "nitt.command_failed"]
    assert fields == [
        {"error": "OperationalError", "cause": "UndefinedTableError"},
        {"error": "FileNotFoundError", "errno": 2, "file": "data/sitemap.json"},
    ]
    assert "hunter2" not in caplog.text and "PROVIDER-WORDS" not in str(logged)


async def test_redo_scans_says_what_it_costs(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    for command in ("ingest-site", "ingest-notices", "refresh"):
        assert await run(world, command, "--help") == ExitCode.OK
        assert "OCR credits" in " ".join(capsys.readouterr().out.split())


async def test_help_opens_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    def connect() -> Any:
        raise AssertionError("opened")

    registrars = [partial(cli.register, connect=connect)]
    for command in ("crawl", "ingest-site", "ingest-notices", "refresh", "flush", "reembed"):
        assert await lynx.run_cli(["nitt", command, "--help"], registrars) == ExitCode.OK
    assert await lynx.run_cli(["nitt", "--help"], registrars) == ExitCode.OK
    assert "reembed" in capsys.readouterr().out


def test_the_nitt_command_is_installed() -> None:
    assert cli.register in lynx.registrars()


async def test_the_installed_command_reads_the_settings(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("lynxlib.deps.configure_logging", lambda *_a: None)
    assert await lynx.run_cli(["nitt", "flush"], [cli.register]) == ExitCode.USAGE
    assert capsys.readouterr().err == "error: DATABASE_URL is not set (add it to .env)\n"
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:hunter2@127.0.0.1:1/none")
    assert await lynx.run_cli(["nitt", "flush"], [cli.register]) == ExitCode.FAILURE
    seen = capsys.readouterr()
    assert "hunter2" not in seen.out + seen.err and "Traceback" not in seen.err
    assert seen.err.rstrip().splitlines()[-1].startswith("error: The database or the system")
