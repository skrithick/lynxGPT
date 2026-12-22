from __future__ import annotations

import argparse
from collections.abc import Coroutine
from importlib.metadata import EntryPoint
from typing import Any

import pytest

from lynxlib import cli
from lynxlib.core.errors import ExitCode, LLMDisabledError
from lynxlib.db import DbSettings, migrate


@pytest.fixture(autouse=True)
def _keep_pytest_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    """`main` replaces the root log handlers, which belong to pytest here."""
    monkeypatch.setattr(cli, "configure_logging", lambda *_a: None)


def _command(name: str, handler: cli.Handler) -> cli.Registrar:
    def register(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
        sub.add_parser(name).set_defaults(handler=handler)

    return register


def _raising(error: BaseException) -> cli.Registrar:
    async def handler(_args: argparse.Namespace) -> int:
        raise error

    return _command("boom", handler)


def test_cli_usage_errors_and_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--help"]) == 0
    assert "db" in capsys.readouterr().out
    assert cli.main(["no-such-command"]) == ExitCode.USAGE
    assert cli.main([]) == ExitCode.USAGE
    assert "usage: lynx" in capsys.readouterr().out
    assert cli.main(["db"]) == ExitCode.USAGE


async def test_a_command_gets_its_arguments_and_sets_the_exit_code() -> None:
    async def handler(args: argparse.Namespace) -> int:
        return int(args.n)

    def register(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
        parser = sub.add_parser("give")
        parser.add_argument("n")
        parser.set_defaults(handler=handler)

    assert await cli.run_cli(["give", "4"], [register]) == 4


async def test_cli_maps_lynx_errors_to_exit_codes(capsys: pytest.CaptureFixture[str]) -> None:
    assert await cli.run_cli(["boom"], [_raising(LLMDisabledError("off"))]) == ExitCode.DISABLED
    assert capsys.readouterr().err == "error: off\n"


async def test_a_refused_setting_is_one_line(capsys: pytest.CaptureFixture[str]) -> None:
    async def handler(_args: argparse.Namespace) -> int:
        DbSettings(database_url="postgresql://u:hunter2@h:54x2/d")
        return 0

    assert await cli.run_cli(["x"], [_command("x", handler)]) == ExitCode.USAGE
    err = capsys.readouterr().err
    assert err.startswith("error: DATABASE_URL") and err.count("\n") == 1
    assert "hunter2" not in err


def test_ctrl_c_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupted(coro: Coroutine[Any, Any, int]) -> int:
        coro.close()
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.asyncio, "run", interrupted)
    assert cli.main([]) == ExitCode.FAILURE


def test_registrars_are_the_entry_points_in_name_order(monkeypatch: pytest.MonkeyPatch) -> None:
    found = [
        EntryPoint("zz", "os.path:join", cli.GROUP),
        EntryPoint("aa", "os.path:split", cli.GROUP),
    ]
    monkeypatch.setattr(cli, "entry_points", lambda group: found if group == cli.GROUP else [])
    assert [r.__name__ for r in cli.registrars()] == ["split", "join"]


def test_the_db_command_is_installed() -> None:
    assert migrate.register in cli.registrars()


def test_missing_database_url_is_one_clear_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert cli.main(["db", "upgrade"]) == 2
    assert capsys.readouterr().err == "error: DATABASE_URL is not set (add it to .env)\n"
