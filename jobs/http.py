"""How fast each host of a board may be read, and the client that keeps to it."""

from __future__ import annotations

import re
from typing import Any

from jobs.settings import JobSettings
from lynxlib.fetch import AsyncFetcher, FetchSettings, SharedPace, host_of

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
# These count requests over all companies on the same servers, so those companies share a pace, and
# a 429 to one holds back the others. Workday counts by server group ("wd1", "wd5").
_CLUSTER = re.compile(r"(?:^|\.)(wd\d+\.myworkday(?:jobs|site)\.com)$")
# Workday: 2 a second is safe. Beyond it the groups differ, so each finds its own pace: in 8 minutes
# wd3 never refused 6.7 a second, while wd1 came down to 2.7 (2026-12-25).
CLUSTER_INTERVAL_S = 0.5
CLUSTER_FASTEST_S = 0.15
CLUSTER_PAUSE_S = 15.0
# Platforms with one limit for all their customers, who may use a domain of their own. They refuse
# with a 403 or 405 and no hint to slow down, so their pace is fixed. Eightfold: 24 companies at 4 a
# second each were refused after 90 s; 2 a second in all went on for 7 minutes. Phenom: 6.7 a second
# in all were refused after some 1,700 requests (2026-12-25), so the limit seems to be on 5 minutes.
PLATFORM_INTERVAL_S = {"eightfold": 0.5, "phenom": 0.25}


def cluster_of(host: str) -> str | None:
    """The Workday servers that a company's board shares with other companies'."""
    found = _CLUSTER.search(host)
    return found[1] if found else None


class Servers:
    """Which boards share their servers with others. A customer's own domain does not show its
    platform, so each board is noted here before it is read."""

    def __init__(self) -> None:
        self._platforms: dict[str, str] = {}

    def of(self, host: str) -> str | None:
        return self._platforms.get(host) or cluster_of(host)

    def note(self, platform: str | None, config: dict[str, Any], url: str) -> str | None:
        """The servers of this board, or None when it has them to itself."""
        host = str(config.get("host") or host_of(str(config.get("base") or url))).lower()
        if platform in PLATFORM_INTERVAL_S:
            self._platforms[host] = platform
        return self.of(host)


def open_http(
    settings: JobSettings, servers: Servers | None = None, **overrides: Any
) -> AsyncFetcher:
    """The one client of a run, for every board. `overrides` are `AsyncFetcher`'s arguments."""
    options: dict[str, Any] = {
        "delay_s": DEFAULT_INTERVAL_S,
        "fastest_s": FASTEST_INTERVAL_S,
        "intervals": HOST_INTERVAL_S,
        "shared": SharedPace(
            (servers or Servers()).of,
            CLUSTER_INTERVAL_S,
            CLUSTER_PAUSE_S,
            fastest_s=CLUSTER_FASTEST_S,
            intervals=PLATFORM_INTERVAL_S,
        ),
        "parallel": settings.jobs_http_concurrency,
        "cookies_per_host": True,
    }
    return AsyncFetcher(
        FetchSettings(
            fetch_timeout_s=settings.jobs_http_timeout_s,
            fetch_retries=settings.jobs_http_retries,
            fetch_user_agent=settings.jobs_user_agent,
        ),
        **(options | overrides),
    )
