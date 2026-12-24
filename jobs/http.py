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
# ask for 1 s in robots.txt. Eightfold turned a faster reader away for some minutes (2026-12-23).
HOST_INTERVAL_S = {
    "api.lever.co": 1.0,
    "api.eu.lever.co": 1.0,
    "api.ashbyhq.com": 1.0,
    "api.smartrecruiters.com": 0.06,
    "eightfold.ai": 0.25,
}
# Workday counts requests over all companies on the same servers ("wd1", "wd5"), so they share a
# pace of their own, and a 429 to one company holds back the others.
_CLUSTER = re.compile(r"(?:^|\.)(wd\d+\.myworkday(?:jobs|site)\.com)$")
# 2 a second went on for 10 minutes; 2.5 were refused again and again (2026-12-23).
CLUSTER_INTERVAL_S = 0.5
CLUSTER_PAUSE_S = 15.0


def cluster_of(host: str) -> str | None:
    """The servers a Workday company shares with others."""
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
