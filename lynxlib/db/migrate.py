"""`lynx db upgrade`: bring the database up to the newest migration."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from lynxlib.core.errors import LynxError
from lynxlib.db.settings import DbSettings

# Beside the `lynxlib` package, so the command works from any directory.
ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"


def upgrade(url: str) -> None:
    """Apply every migration. It runs its own event loop: from inside one, use a thread."""
    from alembic import command
    from alembic.config import Config

    config = Config(ALEMBIC_INI)
    config.attributes["url"] = url  # not an ini option, where a `%` is read as interpolation
    command.upgrade(config, "head")


def _reason(exc: Exception) -> str:
    """The first line of what went wrong, never anything that can quote the URL."""
    if isinstance(exc, DBAPIError):
        text = str(exc.orig)  # the server's or driver's words, without the SQL
    elif isinstance(exc, SQLAlchemyError):
        text = ""  # such as an unparsable URL, which the message repeats
    else:
        text = str(exc)
    return text.partition("\n")[0] or type(exc).__name__


async def _upgrade(_args: argparse.Namespace) -> int:
    from alembic.util import CommandError

    url = DbSettings().require_url()
    try:
        await asyncio.to_thread(upgrade, url)
    except (OSError, SQLAlchemyError, CommandError) as exc:
        raise LynxError(f"database upgrade failed: {_reason(exc)}") from exc
    print("Database is up to date")
    return 0


def register(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    db = sub.add_parser("db", help="database commands")
    commands = db.add_subparsers(metavar="<command>", required=True)
    commands.add_parser("upgrade", help="apply every migration").set_defaults(handler=_upgrade)
