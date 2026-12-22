"""The `lynx` command. Blocks and apps add their own commands from outside.

A package declares, in the entry point group `lynx.commands`, a `register(sub)` that adds parsers
whose defaults set `handler=async def (args) -> int`.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Awaitable, Callable, Sequence
from importlib.metadata import entry_points

from pydantic import ValidationError

from lynxlib.core.errors import ExitCode, LynxError
from lynxlib.core.log import configure_logging

GROUP = "lynx.commands"
Handler = Callable[[argparse.Namespace], Awaitable[int]]
Registrar = Callable[["argparse._SubParsersAction[argparse.ArgumentParser]"], None]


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
