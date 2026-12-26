"""The `lynx jobs` commands: every one runs its operation and says what it did."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from jobs.app import Jobs
from jobs.cli import _connect, register
from jobs.settings import JobSettings
from lynxlib.cache import Cache
from lynxlib.cli import run_cli
from lynxlib.core.clock import SystemClock
from lynxlib.db import Database
from lynxlib.deps import Deps, Settings
from lynxlib.llm.fake import FakeLLM

BOARDS = "slug,company,url,platform,config\nacme,Acme,https://acme.test/careers,,\n"


@pytest.fixture
def run(db: Database, tmp_path: Path) -> Any:
    shared = Settings(_env_file=None)
    deps = Deps(shared, db, Cache.disabled(), FakeLLM(), SystemClock())
    (tmp_path / "boards.csv").write_text(BOARDS, encoding="utf-8")
    own = JobSettings(
        _env_file=None,
        jobs_index_path=tmp_path / "index.sqlite",
        jobs_boards_file=tmp_path / "boards.csv",
    )

    @asynccontextmanager
    async def connect() -> AsyncIterator[Jobs]:
        yield Jobs(deps, own)

    async def command(line: str) -> int:
        return await run_cli(["jobs", *line.split()], [partial(register, connect=connect)])

    return command


@pytest.mark.parametrize(
    ("alt", "left"),
    [("second", []), ("", ["paid"])],
    ids=["a key of its own", "only the shared key"],
)
async def test_the_key_for_answers_is_left_alone_when_jobs_has_its_own(
    monkeypatch: pytest.MonkeyPatch, alt: str, left: list[str]
) -> None:
    for name, value in {
        "LYNX_ENV_FILE": os.devnull,
        "DATABASE_URL": "postgresql://nobody@localhost/none",  # never connected to
        "LLM_API_KEYS": "paid",
        "LLM_ALT_API_KEYS": alt,
        "LLM_ALT_MODELS": "bulk",
        "LLM_ALT_BASE_URL": "https://alt.invalid/v1",
    }.items():
        monkeypatch.setenv(name, value)
    async with _connect() as jobs:
        assert jobs.deps.settings.llm_api_keys == left
        assert jobs.deps.llm.settings.llm_api_keys == left  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "command",
    [
        *("import", "scrape", "format", "claude-list", "claude-send --all", "claude-run"),
        *("index", "index --rebuild", "prune"),
    ],
)
async def test_a_command_says_what_it_did(
    run: Any, command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await run(command) == 0
    assert isinstance(json.loads(capsys.readouterr().out.splitlines()[-1]), dict)


async def test_status(run: Any, capsys: pytest.CaptureFixture[str]) -> None:
    assert await run("import") == 0
    assert await run("status") == 0
    out = capsys.readouterr().out
    assert "boards: 1\n" in out
    assert "texts to format: 0\n" in out
    assert "waiting for claude: 0\n" in out
    assert "input tokens last 24h: 0\n" in out


async def test_what_is_wrong_is_a_usage_error(run: Any, capsys: pytest.CaptureFixture[str]) -> None:
    assert await run("scrape --board nope") == 2
    assert "no active board" in capsys.readouterr().err
    for wrong in ("claude-send", "claude-send acme --all", "scrape --limit 0", "serve"):
        assert await run(wrong) == 2, wrong


async def test_worker_and_discover_call_their_operations(
    run: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    worked = []

    async def work(deps: Deps, settings: JobSettings) -> None:
        worked.append(settings)

    monkeypatch.setattr("jobs.worker.work", work)
    assert await run("worker") == 0
    assert len(worked) == 1
    boards = tmp_path / "boards.csv"
    monkeypatch.setenv("JOBS_BOARDS_FILE", str(boards))
    urls = tmp_path / "urls.txt"
    urls.write_text("https://unknown.test/careers\n", encoding="utf-8")
    assert await run(f"discover {urls.as_posix()}") == 0
    assert json.loads(capsys.readouterr().out)["skipped"] == {"not a known platform": 1}
    assert "acme" in boards.read_text(encoding="utf-8")
