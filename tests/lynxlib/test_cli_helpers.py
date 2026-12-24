"""What commands use: errors that quote nothing, and a number argument."""

from __future__ import annotations

import argparse

import pytest
from sqlalchemy.exc import OperationalError

from lynxlib.cli import positive, run_cli, safe_errors
from lynxlib.core.errors import ExitCode, LLMQuotaError, NotFound

SECRET = "postgresql://user:hunter2@host/db"


@pytest.mark.parametrize(
    ("error", "shown"),
    [
        (
            LLMQuotaError(SECRET),
            "The language model is unavailable; try again later (llm_quota)",
        ),
        (
            OperationalError(f"SELECT '{SECRET}'", {"p": SECRET}, ConnectionError(SECRET)),
            "The database or the system failed (OperationalError)",
        ),
        (OSError(5, SECRET), "The database or the system failed (OSError)"),
    ],
)
async def test_an_error_is_one_line_that_quotes_nothing(
    error: Exception,
    shown: str,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def handler(_args: argparse.Namespace) -> int:
        with safe_errors():
            raise error

    def register(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
        sub.add_parser("boom").set_defaults(handler=handler)

    assert await run_cli(["boom"], [register]) == ExitCode.FAILURE
    assert capsys.readouterr().err == f"error: {shown}\n"
    logged = [r.__dict__["lynx"][2] for r in caplog.records]
    assert "hunter2" not in repr(logged)
    if isinstance(error, OperationalError):
        assert logged == [{"error": "OperationalError", "cause": "ConnectionError"}]


def test_errors_meant_for_the_user_and_bugs_pass_through() -> None:
    for error in (NotFound("no such item"), ValueError("a bug")):
        with pytest.raises(type(error)) as caught, safe_errors():
            raise error
        assert caught.value is error


def test_positive() -> None:
    assert positive("12") == 12
    for text in ("0", "-1", "1.5", "", "x"):
        with pytest.raises(argparse.ArgumentTypeError, match="above 0"):
            positive(text)
