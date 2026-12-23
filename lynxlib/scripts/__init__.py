"""What a scraper script may import: `Context` and the errors its requests raise.

A script is one file with a literal `META` dict and `scrape(ctx) -> list[dict]`. It is checked
by `guard` and run by `executor.run_script` in a child process. Keep this module light and
export nothing that leads to the rest of the process: add a name to `guard.KIT_NAMES` too.
"""

from __future__ import annotations

from lynxlib.fetch import BlockedError, FetchError, HttpError, Response, UnreachableError
from lynxlib.scripts.context import Context

__all__ = ["BlockedError", "Context", "FetchError", "HttpError", "Response", "UnreachableError"]
