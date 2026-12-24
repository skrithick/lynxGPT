"""Run a board's scraper script in the library's sandbox and judge what came out."""

from __future__ import annotations

from collections.abc import Collection

from jobs.listing import Listing
from jobs.settings import JobSettings
from lynxlib.core.errors import LynxError
from lynxlib.scripts.executor import ExecResult, run_source
from lynxlib.scripts.guard import GuardViolation, read_meta
from lynxlib.scripts.settings import ScriptSettings

REQUEST_INTERVAL_S = 0.25
REQUESTS_AT_ONCE = 4
MAX_RESULT_BYTES = 200_000_000  # Accenture alone lists some 24,000 jobs, each with its text
FAILED_DETAILS_TO_RAISE = 3


class ScriptError(LynxError):
    """`kind` is guard_violation, blocked, unreachable, timeout or script_error."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message, code=kind)
        self.kind = kind


def script_settings(settings: JobSettings) -> ScriptSettings:
    return ScriptSettings(
        sdk_request_delay_s=REQUEST_INTERVAL_S,
        sdk_per_host=REQUESTS_AT_ONCE,
        sdk_retries=settings.jobs_http_retries,
        sdk_timeout_s=settings.jobs_http_timeout_s,
        sdk_user_agent=settings.jobs_user_agent,
        crawl_nav_timeout_s=settings.jobs_http_timeout_s,
        scrape_timeout_s=settings.jobs_board_timeout_s,
    )


def read_result(result: ExecResult) -> Listing:
    """What a script found. Raises `ScriptError`, also when no job's own page could be read."""
    if result.error_kind:
        raise ScriptError(result.error_kind, result.error or "")
    if result.details_failed == result.details >= FAILED_DETAILS_TO_RAISE:
        last = "".join(result.stderr_tail.splitlines()[-1:])
        raise ScriptError("script_error", f"all {result.details} job pages failed\n{last}")
    return Listing(result.records, result.complete)


async def run_script(
    source: str, url: str, settings: JobSettings, *, known: Collection[str] = ()
) -> Listing:
    """What a scraper script finds. Raises `ScriptError`.

    `known` holds the `ats_id`s whose stored text is still good, so their pages are not read.
    """
    try:
        domains = read_meta(source)["allowed_domains"]
    except GuardViolation as exc:
        raise ScriptError("guard_violation", exc.message) from exc
    result = await run_source(
        source,
        site_url=url,
        allowed_domains=domains,
        mode="headless",
        settings=script_settings(settings),
        known=known,
        known_key="ats_id",
        max_result_bytes=MAX_RESULT_BYTES,
    )
    return read_result(result)
