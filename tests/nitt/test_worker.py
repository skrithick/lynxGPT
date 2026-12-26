"""The worker that keeps looking for new notices."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from ingest_fakes import World
from pydantic import ValidationError
from sqlalchemy.exc import OperationalError

from lynxlib.core.errors import Conflict, LLMQuotaError
from lynxlib.db import Database
from nitt import cli, operations, worker
from nitt.app import Nitt
from nitt.settings import NittSettings


@pytest.fixture
def nitt(db: Database, tmp_path: Path) -> Nitt:
    return World(db, tmp_path).nitt()


async def test_it_looks_at_once_and_sooner_again_after_a_failure(
    nitt: Nitt, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcomes: list[Exception | None] = [None, OSError("down"), Conflict("running"), None]
    waits: list[float] = []

    async def look(_: Nitt) -> None:
        if outcome := outcomes.pop(0):
            raise outcome

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        if not outcomes:
            raise asyncio.CancelledError

    async def repeat(*args: Any, **kw: Any) -> None:
        await real(*args, **kw, sleep=sleep)

    real = worker.repeat
    monkeypatch.setattr(operations, "update_notices", look)
    monkeypatch.setattr(worker, "repeat", repeat)
    with pytest.raises(asyncio.CancelledError):
        await worker.work(nitt)
    assert waits == [7200, 1800, 1800, 7200]


@pytest.mark.parametrize(
    "error",
    [
        OperationalError("SELECT hunter2", {}, Exception("postgresql://u:hunter2@host")),
        OSError("hunter2"),
        LLMQuotaError("key hunter2"),
    ],
)
async def test_a_failure_is_logged_without_its_text(
    nitt: Nitt,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    async def fail(_: Nitt) -> None:
        raise error

    monkeypatch.setattr(operations, "update_notices", fail)
    assert await worker.update(nitt)
    seen = capsys.readouterr()
    assert "The notices were not updated" in caplog.text + seen.err + seen.out
    said = seen.err + seen.out + "".join(str(vars(r)) for r in caplog.records)
    assert "hunter2" not in said


def test_the_pace_has_a_floor() -> None:
    with pytest.raises(ValidationError):
        NittSettings(nitt_notices_every_minutes=1)


async def test_the_commands_leave_the_shared_database_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("lynxlib.deps.configure_logging", lambda *_a: None)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@127.0.0.1:1/shared")
    monkeypatch.setenv("NITT_DATABASE_URL", "postgresql://u:p@127.0.0.1:1/own")
    seen: list[str] = []
    real = Database.from_settings

    def note(settings: Any, url: str | None = None) -> Database:
        seen.append(url or settings.database_url)
        return real(settings, url) if url else real(settings)

    monkeypatch.setattr(Database, "from_settings", note)
    async with cli._connect():
        pass
    assert seen and all(url.endswith("/own") for url in seen)
