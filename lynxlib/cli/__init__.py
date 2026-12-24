"""The `lynx` command. Blocks and apps add their own commands from outside.

A package declares, in the entry point group `lynx.commands`, a `register(sub)` that adds parsers
whose defaults set `handler=async def (args) -> int`.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from importlib.metadata import entry_points

from pydantic import ValidationError

from lynxlib.core.errors import LLM_UNAVAILABLE, ExitCode, LLMCallError, LynxError
from lynxlib.core.log import configure_logging, get_logger

log = get_logger("cli")

GROUP = "lynx.commands"
Handler = Callable[[argparse.Namespace], Awaitable[int]]
Registrar = Callable[["argparse._SubParsersAction[argparse.ArgumentParser]"], None]


def positive(text: str) -> int:
    """An argument's `type=`: a whole number above 0."""
    number = int(text) if text.isdecimal() else 0
    if number < 1:
        raise argparse.ArgumentTypeError("must be a whole number above 0")
    return number


@contextmanager
def safe_errors() -> Iterator[None]:
    """Around a command's work: a failed model call, database or system error ends the command
    with one line that says only what kind it was. Its own text can quote a key or a URL."""
    from sqlalchemy.exc import SQLAlchemyError

    try:
        yield
    except LLMCallError as exc:
        raise LynxError(f"{LLM_UNAVAILABLE} ({exc.code})") from exc
    except (OSError, SQLAlchemyError) as exc:
        log.warning("cli.command_failed", "A command failed", **_safe_detail(exc))
        raise LynxError(f"The database or the system failed ({type(exc).__name__})") from exc


def _safe_detail(exc: Exception) -> dict[str, object]:
    """What can be logged of the error: never a statement, its parameters or a URL."""
    detail: dict[str, object] = {"error": type(exc).__name__}
    if isinstance(exc, OSError):
        detail |= {"errno": exc.errno, "file": exc.filename}
    elif driver := getattr(exc, "orig", None):
        detail["cause"] = type(driver.__cause__ or driver).__name__
    return detail


def registrars() -> list[Registrar]:
    return [ep.load() for ep in sorted(entry_points(group=GROUP), key=lambda ep: ep.name)]


def _error_line(exc: ValidationError) -> str:
    """Which settings were refused and why, without their values."""
    return "; ".join(
        f"{'.'.join(map(str, e['loc'])).upper()}: {e['msg'].removeprefix('Value error, ')}"
        for e in exc.errors()
    )


async def run_cli(argv: Sequence[str], registrars: Sequence[Registrar]) -> int:
    """Parse and run one command inside the current event loop."""
    parser = argparse.ArgumentParser(prog="lynx", description="Run a lynx command")
    sub = parser.add_subparsers(metavar="<command>")
    for register in registrars:
        register(sub)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # argparse has already printed the help or the mistake
        return ExitCode.USAGE if exc.code else ExitCode.OK
    handler: Handler | None = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return ExitCode.USAGE
    try:
        return await handler(args)
    except LynxError as exc:
        print(f"error: {exc.message}", file=sys.stderr)
        return exc.exit_code
    except ValidationError as exc:
        print(f"error: {_error_line(exc)}", file=sys.stderr)
        return ExitCode.USAGE


def main(argv: list[str] | None = None) -> int:
    configure_logging()
    try:
        return asyncio.run(run_cli(sys.argv[1:] if argv is None else argv, registrars()))
    except KeyboardInterrupt:
        return ExitCode.FAILURE
