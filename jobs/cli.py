"""`lynx jobs ...`: parse the arguments, call the operation, say what it did.

Registering runs for every `lynx` command, so what is heavy is imported when one of these runs.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lynxlib.cli import positive, safe_errors
from lynxlib.core.errors import ExitCode, UsageError

if TYPE_CHECKING:
    from jobs.app import Jobs
    from jobs.store import BoardResult

Connect = Callable[[], "AbstractAsyncContextManager[Jobs]"]
Command = Callable[["Jobs", argparse.Namespace], Awaitable[int]]


@asynccontextmanager
async def _connect() -> AsyncIterator[Jobs]:
    """The app with the settings of the environment, closed at the end."""
    from jobs.app import Jobs
    from lynxlib.deps import Settings, build_deps

    settings = Settings()
    if settings.llm_alt_api_keys:  # the other key is for answers and may cost money
        settings.llm_api_keys = []
    async with build_deps(settings) as deps:
        yield Jobs(deps)


def _say(**values: Any) -> None:
    print(json.dumps(values, default=str, ensure_ascii=False))


async def _import(jobs: Jobs, _: argparse.Namespace) -> int:
    from jobs import operations

    _say(**await operations.import_boards(jobs))
    return ExitCode.OK


async def _scrape(jobs: Jobs, args: argparse.Namespace) -> int:
    from jobs.pipeline import scrape

    def show(r: BoardResult) -> None:
        note = f"  ({r.reason})" if r.reason else ""
        found = f"{len(r.jobs)} jobs, {r.added} new, {r.updated} changed, {r.removed} gone"
        print(f"{r.board.slug}: {r.status} {r.method or '-'}: {found}{note}", flush=True)

    deps = jobs.deps
    done = await scrape(
        deps.db, jobs.settings, deps.clock, slugs=args.board, limit=args.limit, on_saved=show
    )
    if args.board and not done.boards:
        raise UsageError("no active board has that name; see `lynx jobs import`")
    _say(**{**asdict(done), "boards": dict(done.boards), "methods": dict(done.methods)})
    return ExitCode.FAILURE if done.lost else ExitCode.OK


async def _format(jobs: Jobs, args: argparse.Namespace) -> int:
    from jobs.formatter import format_pending
    from jobs.labels import label_new

    deps = jobs.deps
    parallel = jobs.settings.jobs_llm_parallel
    labels = await label_new(deps.db, deps.llm, deps.clock, parallel=parallel)
    _say(labels=asdict(labels))
    if labels.stopped_by:
        return ExitCode.OK
    done = await format_pending(
        deps.db,
        deps.llm,
        jobs.settings,
        deps.clock,
        limit=args.limit,
        llm_settings=deps.settings,
    )
    _say(**asdict(done))
    return ExitCode.OK


async def _claude_list(jobs: Jobs, args: argparse.Namespace) -> int:
    from jobs import claude_queue

    page = await claude_queue.list_sites(jobs.deps.db, args.state)
    for site in page["items"]:
        print(f"{site['slug']}  {site['url']}\n    {site['note'] or site['reason']}")
    _say(**page["counts"])
    return ExitCode.OK


async def _claude_send(jobs: Jobs, args: argparse.Namespace) -> int:
    from jobs import claude_queue

    if bool(args.board) == args.all:
        raise UsageError("name the sites to send, or use --all")
    slugs = None if args.all else args.board
    _say(approved=await claude_queue.approve(jobs.deps.db, slugs, jobs.deps.clock))
    return ExitCode.OK


async def _claude_run(jobs: Jobs, args: argparse.Namespace) -> int:
    from jobs import claude_queue

    deps = jobs.deps
    done = await claude_queue.ask_and_collect(deps.db, jobs.settings, deps.clock)
    _say(**asdict(done))
    return ExitCode.FAILURE if done.stopped_by else ExitCode.OK


async def _index(jobs: Jobs, args: argparse.Namespace) -> int:
    from jobs.index import sync_index

    deps = jobs.deps
    done = await sync_index(deps.db, jobs.settings, deps.clock, rebuild=args.rebuild)
    _say(**asdict(done))
    return ExitCode.OK


async def _status(jobs: Jobs, _: argparse.Namespace) -> int:
    from jobs import operations
    from jobs.pipeline import why_held

    totals, last_day = await operations.status(jobs)
    for name, value in totals.items():
        print(f"{name.replace('_', ' ')}: {value}")
    print("last 24 hours:")
    for r in last_day:
        print(f"  {r['status']} {r['method']}: {r['boards']} boards, {r['found']} jobs")
    held, _room = await why_held(jobs.deps.db, jobs.settings)
    if held == "waiting_texts":
        print("scraping waits: enough texts to format; it goes on as they are formatted")
    elif held:
        print(
            f"warning: scraping stopped at {jobs.settings.jobs_database_max_mb} MB"
            f" (JOBS_DATABASE_MAX_MB); the free Supabase plan ends at {operations.SIZE_LIMIT_MB}."
            " Lower JOBS_REMOVED_KEEP_DAYS or JOBS_MAX_AGE_DAYS, or upgrade.",
            file=sys.stderr,
        )
    return ExitCode.OK


async def _prune(jobs: Jobs, _: argparse.Namespace) -> int:
    from jobs.store import prune

    _say(**await prune(jobs.deps.db, jobs.settings, jobs.deps.clock.now()))
    return ExitCode.OK


async def _worker(jobs: Jobs, _: argparse.Namespace) -> int:
    from jobs.worker import work

    await work(jobs.deps, jobs.settings)
    return ExitCode.OK


async def _discover(args: argparse.Namespace) -> int:
    """Needs no database: it only edits the boards file."""
    from jobs.operations import discover_boards
    from jobs.settings import JobSettings

    with safe_errors():
        found = await discover_boards(args.path, JobSettings())
    _say(added=len(found.rows), skipped=dict(found.skipped))
    return ExitCode.OK


def _handler(command: Command, connect: Connect) -> Callable[[argparse.Namespace], Awaitable[int]]:
    async def handle(args: argparse.Namespace) -> int:
        with safe_errors():
            async with connect() as jobs:
                return await command(jobs, args)

    return handle


def register(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], *, connect: Connect = _connect
) -> None:
    """`connect` is for tests."""
    commands = sub.add_parser("jobs", help="job boards, formatting and search").add_subparsers(
        metavar="<command>", required=True
    )

    def add(name: str, command: Command, about: str, limit: str = "") -> argparse.ArgumentParser:
        parser = commands.add_parser(name, help=about, description=about)
        parser.set_defaults(handler=_handler(command, connect))
        if limit:
            parser.add_argument(
                "--limit", type=positive, metavar="N", help=f"at most this many {limit}"
            )
        return parser

    about = "add boards with jobs in India from lists of URLs"
    p = commands.add_parser("discover", help=about, description=about)
    p.set_defaults(handler=_discover)
    p.add_argument("path", nargs="+", type=Path, help="a .txt file of URLs, or a folder of them")
    add("import", _import, "load boards.csv")
    p = add("scrape", _scrape, "read every due board once", limit="boards")
    p.add_argument("--board", action="append", default=[], metavar="SLUG", help="only this one")
    add("format", _format, "format new job texts with the model", limit="texts")
    p = add("claude-list", _claude_list, "sites no other tier could read")
    p.add_argument("--state", default="waiting", choices=("waiting", "approved", "failed", "done"))
    p = add("claude-send", _claude_send, "allow Claude to write their scrapers")
    p.add_argument("board", nargs="*", metavar="SLUG")
    p.add_argument("--all", action="store_true", help="every waiting site")
    add("claude-run", _claude_run, "ask for the allowed scrapers, and take in what is written")
    p = add("index", _index, "bring the search index up to date")
    p.add_argument("--rebuild", action="store_true", help="build it again from nothing")
    add("status", _status, "counts, the last day's runs and the database size")
    add("prune", _prune, "delete long-removed jobs, unused texts and old runs")
    add("worker", _worker, "keep scraping, formatting and writing scrapers")
