"""How fast each host of a board may be read, and the client that keeps to it."""

from __future__ import annotations

import re
from typing import Any

from jobs.settings import JobSettings
from lynxlib.fetch import AsyncFetcher, FetchSettings, SharedPace

# Seconds between request starts to a host: at first, and at best while it answers quickly.
# Oracle took 12/s without one (2026-12-23).
DEFAULT_INTERVAL_S = 0.25
FASTEST_INTERVAL_S = 0.04
# Fixed, for a host or any subdomain of it. SmartRecruiters takes 17/s (2026-12-15). Lever and Ashby
# ask for 1 s in robots.txt.
HOST_INTERVAL_S = {
    "api.lever.co": 1.0,
    "api.eu.lever.co": 1.0,
    "api.ashbyhq.com": 1.0,
    "api.smartrecruiters.com": 0.06,
}
# These count requests over all companies on the same servers: Workday on "wd1", "wd5" and so on,
# Eightfold on one front for all. So those companies share a pace, and a 429 to one holds back the
# others.
_CLUSTER = re.compile(r"(?:^|\.)(wd\d+\.myworkday(?:jobs|site)\.com|eightfold\.ai)$")
# Workday: 2 a second went on for 10 minutes; 2.5 were refused again and again (2026-12-23).
# Eightfold: 24 companies at 4 a second each were all refused after 90 s, with a 405 (2026-12-24).
CLUSTER_INTERVAL_S = 0.5
CLUSTER_PAUSE_S = 15.0


def cluster_of(host: str) -> str | None:
    """The servers that a company's board shares with other companies'."""
    found = _CLUSTER.search(host)
    return found[1] if found else None


def open_http(settings: JobSettings, **overrides: Any) -> AsyncFetcher:
    """The one client of a run, for every board. `overrides` are `AsyncFetcher`'s arguments."""
    options: dict[str, Any] = {
        "delay_s": DEFAULT_INTERVAL_S,
        "fastest_s": FASTEST_INTERVAL_S,
        "intervals": HOST_INTERVAL_S,
        "shared": SharedPace(cluster_of, CLUSTER_INTERVAL_S, CLUSTER_PAUSE_S),
        "parallel": settings.jobs_http_concurrency,
    }
    return AsyncFetcher(
        FetchSettings(
            fetch_timeout_s=settings.jobs_http_timeout_s,
            fetch_retries=settings.jobs_http_retries,
            fetch_user_agent=settings.jobs_user_agent,
        ),
        **(options | overrides),
    )
