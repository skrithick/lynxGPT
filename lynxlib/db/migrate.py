"""`lynx db upgrade`: bring the database up to the newest migration."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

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


async def _upgrade(_args: argparse.Namespace) -> int:
    await asyncio.to_thread(upgrade, DbSettings().require_url())
    print("Database is up to date")
    return 0


def register(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    db = sub.add_parser("db", help="database commands")
    commands = db.add_subparsers(metavar="<command>", required=True)
    commands.add_parser("upgrade", help="apply every migration").set_defaults(handler=_upgrade)
