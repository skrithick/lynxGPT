"""`lynx nitt ...`: parse the arguments, call the operation, say what it did.

Registering runs for every `lynx` command, so what is heavy is imported when one of these runs.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import TYPE_CHECKING

from lynxlib.core.errors import LLM_UNAVAILABLE, ExitCode, LLMCallError, LynxError
from lynxlib.core.log import get_logger

if TYPE_CHECKING:
    from nitt.app import Nitt
    from nitt.ingest import IngestSummary, SiteIngestSummary

Connect = Callable[[], "AbstractAsyncContextManager[Nitt]"]
Command = Callable[["Nitt", argparse.Namespace], Awaitable[int]]

log = get_logger("nitt.cli")

_KEPT = "Stored conversions under converted/ are kept: they cost credits."


@asynccontextmanager
async def _connect() -> AsyncIterator[Nitt]:
    """The app with the settings of the environment, closed at the end.

    All of it is on NITT's own database if it has one, the counts of tokens too: no command needs
    the accounts, and the other database belongs to another app.
    """
    from lynxlib.deps import Settings, build_deps
    from nitt.app import build_nitt
    from nitt.settings import NittSettings

    settings = Settings()
    if own := NittSettings().nitt_database_url:
        settings = settings.model_copy(update={"database_url": own})
    async with build_deps(settings) as deps:
        nitt = build_nitt(deps)
        try:
            yield nitt
        finally:
            if nitt.deps.db is not deps.db:
                await nitt.deps.db.dispose()


def _report(label: str, summary: SiteIngestSummary | IngestSummary) -> int:
    """Print an ingestion's counts and judge them: the exit code of that step."""
    counts = summary.model_dump()
    line = ", ".join(f"{n} {name}" for name, n in counts.items())
    print(f"{label}: {line.replace('scraped', 'stored')}")
    if summary.failed:
        print(f"{summary.failed} failed; the next run tries them again.")
    handled = sum(n for name, n in counts.items() if name not in ("failed", "skipped"))
    if summary.failed > handled:  # a few dead links are normal, most of a run is not
        problem = "more items failed than were handled"
    elif "new" in counts and not handled and not summary.failed:  # notices are always listed
        problem = "nothing was handled; the notice list gave no usable link"
    else:
        return ExitCode.OK
    print(f"error: {label}: {problem}", file=sys.stderr)
    return ExitCode.FAILURE


async def _crawl(nitt: Nitt, args: argparse.Namespace) -> int:
    from nitt import operations

    found = await operations.crawl(nitt, max_pages=args.max_pages)
    print(f"Crawl: {found.pages_found} pages in the sitemap")
    return ExitCode.OK


async def _ingest_site(nitt: Nitt, args: argparse.Namespace) -> int:
    from nitt import operations

    done = await operations.update_site(nitt, max_new=args.max_pages, redo_scans=args.redo_scans)
    return _report("Pages", done)


async def _ingest_notices(nitt: Nitt, args: argparse.Namespace) -> int:
    from nitt import operations

    return _report("Notices", await operations.update_notices(nitt, redo_scans=args.redo_scans))


async def _refresh(nitt: Nitt, args: argparse.Namespace) -> int:
    from nitt import operations

    done = await operations.refresh(nitt, max_pages=args.max_pages, redo_scans=args.redo_scans)
    print(f"Crawl: {done.crawl.pages_found} pages in the sitemap")
    codes = [_report("Pages", done.pages), _report("Notices", done.notices)]
    return max(codes)


async def _flush(nitt: Nitt, args: argparse.Namespace) -> int:
    from nitt import operations

    if not args.yes:
        counts = await operations.stored_counts(nitt)
        print("flush would delete:")
        for label, table in (
            ("notices", "notice"),
            ("notice versions", "noticeversion"),
            ("site pages", "sitepage"),
            ("chunks", "chunk"),
        ):
            print(f"  {label}: {counts[table]}")
        print("  the stored files under notices/ and pages/")
        print("  the sitemap's list of pages")
        print(_KEPT)
        print("Nothing was deleted. Run it again with --yes to delete.")
        return ExitCode.USAGE
    done = await operations.flush(nitt)
    tables = ", ".join(done.tables_cleared)
    print(f"Emptied the tables {tables}.")
    print(_KEPT)
    code = ExitCode.OK
    if done.sitemap_reset:
        print("Emptied the sitemap.")
    else:
        code = ExitCode.FAILURE
        print(
            "error: the tables are cleared, but the sitemap could not be emptied. "
            "Run flush --yes again.",
            file=sys.stderr,
        )
    if done.objects_removed is not None:
        print(f"Deleted {done.objects_removed} stored files.")
    if done.storage_error:
        code = ExitCode.FAILURE
        unknown = "" if done.objects_removed is not None else (
            " How many stored files were deleted is not known."
        )  # fmt: skip
        print(
            "error: the database is cleared, but stored files may be left: "
            f"{done.storage_error}.{unknown} Run flush --yes again to delete them.",
            file=sys.stderr,
        )
    return code


async def _reembed(nitt: Nitt, args: argparse.Namespace) -> int:
    from nitt import operations

    try:
        changed = await operations.reembed(nitt)
    except LLMCallError as exc:
        raise LynxError(
            f"{LLM_UNAVAILABLE} ({exc.code}). What was already embedded again is kept; "
            "run reembed again to go on."
        ) from exc
    print(f"Embedded {changed} chunks again")
    return ExitCode.OK


async def _worker(nitt: Nitt, _: argparse.Namespace) -> int:
    from nitt.worker import work

    await work(nitt)
    return ExitCode.OK


def _handler(command: Command, connect: Connect) -> Callable[[argparse.Namespace], Awaitable[int]]:
    async def handle(args: argparse.Namespace) -> int:
        from sqlalchemy.exc import SQLAlchemyError

        # Their own text can quote a key or a database URL, so only the kind is printed.
        try:
            async with connect() as nitt:
                return await command(nitt, args)
        except LLMCallError as exc:
            raise LynxError(f"{LLM_UNAVAILABLE} ({exc.code})") from exc
        except (OSError, SQLAlchemyError) as exc:
            log.warning("nitt.command_failed", "A command failed", **_safe_detail(exc))
            raise LynxError(f"The database or the system failed ({type(exc).__name__})") from exc

    return handle


def _safe_detail(exc: Exception) -> dict[str, object]:
    """What can be logged of a system or database error: never a statement, its parameters or
    a URL."""
    detail: dict[str, object] = {"error": type(exc).__name__}
    if isinstance(exc, OSError):
        detail |= {"errno": exc.errno, "file": exc.filename}
    elif driver := getattr(exc, "orig", None):
        detail["cause"] = type(driver.__cause__ or driver).__name__
    return detail


def _positive(text: str) -> int:
    number = int(text) if text.isdecimal() else 0
    if number < 1:
        raise argparse.ArgumentTypeError("must be a whole number above 0")
    return number


def register(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], *, connect: Connect = _connect
) -> None:
    """`connect` is for tests."""
    nitt = sub.add_parser("nitt", help="update the NITT app's data")
    commands = nitt.add_subparsers(metavar="<command>", required=True)
    for name, command, about, max_pages, redo_scans in (
        ("crawl", _crawl, "add the site's new pages to the sitemap", True, False),
        ("ingest-site", _ingest_site, "fetch the sitemap's pages and store them", True, True),
        ("ingest-notices", _ingest_notices, "fetch the notices and store them", False, True),
        ("refresh", _refresh, "crawl, then ingest pages, then notices", True, True),
        ("flush", _flush, "delete the stored notices, pages and files", False, False),
        ("reembed", _reembed, "embed again what another model embedded", False, False),
        ("worker", _worker, "keep looking for new notices, until stopped", False, False),
    ):
        parser = commands.add_parser(name, help=about, description=about)
        parser.set_defaults(handler=_handler(command, connect))
        if max_pages:
            parser.add_argument(
                "--max-pages",
                type=_positive,
                metavar="N",
                help="at most N new pages (not in the database, or for a crawl the sitemap)"
                + ("; notices are not limited" if name == "refresh" else ""),
            )
        if redo_scans:
            parser.add_argument(
                "--redo-scans",
                action="store_true",
                help="read unchanged scans again (free where a conversion is stored, costs OCR "
                "credits where not) and try given-up ones again",
            )
        if name == "flush":
            parser.add_argument("--yes", action="store_true", help="delete, do not only say what")
