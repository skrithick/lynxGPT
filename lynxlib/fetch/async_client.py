"""One async HTTP client for many sites: paced per host, bounded overall, with retries."""

from __future__ import annotations

import asyncio
import json as jsonlib
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx

from lynxlib.fetch.client import (
    FetchError,
    Response,
    UnreachableError,
    backoff_s,
    to_response,
)
from lynxlib.fetch.settings import FetchSettings
from lynxlib.fetch.transport import AsyncPublicTransport
from lynxlib.fetch.urls import host_of

QUICK_S = 2.0  # a slower answer means the host has enough to do
SLOWEST_DELAY_S = 2.0  # what refusals slow a host down to
SHARED_PAUSE_CAP_S = 60.0
SHARED_FASTER, SHARED_SLOWER = 0.99, 1.25  # a group's pace after an answer, after a refusal
SHARED_CAREFUL_S = 180.0  # after a refusal, before a group is tried at a faster pace again


@dataclass(frozen=True)
class SharedPace:
    """For hosts whose servers count requests together: `group_of` names a host's servers, or None.

    A group's requests start `interval_s` apart. A 429 to one host holds back the whole group for
    `pause_s`, twice as long with each further attempt.

    With `fastest_s` this adapts: down to `fastest_s` while the group answers, and up at each 429 or
    503, but never above `interval_s`, which must be a pace known to be safe. For some minutes
    after a refusal it stays there.
    `intervals` fixes the pace of the groups it names.
    """

    group_of: Callable[[str], str | None]
    interval_s: float
    pause_s: float
    fastest_s: float | None = None
    intervals: Mapping[str, float] = field(default_factory=dict)

    def adapts(self, group: str) -> bool:
        return self.fastest_s is not None and group not in self.intervals


def read_json(response: Response) -> Any:
    """The body as JSON, or a `FetchError`.

    Read from its bytes, unlike `Response.json`: sites name a wrong charset for what is UTF-8.
    """
    try:
        return jsonlib.loads(response.content)
    except ValueError as exc:
        raise FetchError(f"not JSON: {response.url}", response.status) from exc


class AsyncFetcher:
    """Reads many hosts at once: `parallel` requests in flight, and a pace of its own for each host.

    Requests to a host start `delay_s` apart. With `fastest_s` this adapts: down to `fastest_s`
    while the host answers quickly, and up for good when it refuses (429, 503). `intervals` fixes
    the delay of the hosts it names and of their subdomains.

    It connects to public addresses only, redirects included; `private_hosts` are exact names that
    may be private. A `transport` passed in replaces that check. Cookies are kept: in one store, or
    with `cookies_per_host` in one for each host asked, which hundreds of hosts need. All cookies of
    a store are looked through at each request, so that one store for all makes a long run slow.
    """

    def __init__(
        self,
        settings: FetchSettings,
        *,
        delay_s: float | None = None,
        fastest_s: float | None = None,
        intervals: Mapping[str, float] | None = None,
        shared: SharedPace | None = None,
        parallel: int = 20,
        cookies_per_host: bool = False,
        private_hosts: Iterable[str] = (),
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._delay = settings.fetch_delay_s if delay_s is None else delay_s
        if self._delay < 0 or parallel < 1:
            raise ValueError("parallel must be at least 1 and delay_s not negative")
        self._retries = settings.fetch_retries
        self._fastest = fastest_s
        self._intervals = dict(intervals or {})
        self._shared = shared
        self._sleep = sleep
        self._mono = monotonic
        self._slots = asyncio.Semaphore(parallel)
        self._next: dict[str, float] = {}
        self._gaps: dict[str, float] = {}  # of the hosts whose pace adapts
        self._floors: dict[str, float] = {}
        self._group_gaps: dict[str, float] = {}  # the same for groups, which can be named as a host
        self._group_slowed: dict[str, float] = {}  # when a group's pace last went up
        self._turn: dict[str, asyncio.Lock] = {}
        self._transport = transport or AsyncPublicTransport(
            max_connections=parallel,
            private_hosts=private_hosts,
            verify=settings.fetch_verify_tls,
        )
        self._settings = settings
        self._client = self._new_client()
        # One client is one store of cookies. All use the one transport, closed with `_client`.
        self._clients: dict[str, httpx.AsyncClient] | None = {} if cookies_per_host else None

    def _new_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            follow_redirects=True,
            timeout=self._settings.fetch_timeout_s,
            headers={"User-Agent": self._settings.fetch_user_agent},
            transport=self._transport,
        )

    def _client_of(self, host: str) -> httpx.AsyncClient:
        if self._clients is None:
            return self._client
        if host not in self._clients:
            self._clients[host] = self._new_client()
        return self._clients[host]

    async def aclose(self) -> None:
        await self._client.aclose()

    async def get_json(
        self,
        url: str,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        return read_json(await self.request("GET", url, params=params, headers=headers))

    async def post_json(
        self, url: str, json: Any = None, headers: Mapping[str, str] | None = None
    ) -> Any:
        return read_json(await self.request("POST", url, json=json, headers=headers))

    async def get_text(
        self,
        url: str,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> str:
        return (await self.request("GET", url, params=params, headers=headers)).text

    async def _pace(self, host: str) -> float | None:
        """Wait for the host's next start, first come first served; the adaptive delay it used.

        Nothing is reserved ahead: a caller that gives up leaves no gap for the others.
        """
        fixed = next(
            (v for k, v in self._intervals.items() if host == k or host.endswith("." + k)), None
        )
        if fixed is not None:
            await self._turn_of(host, lambda: fixed)
            return None
        used = None
        if self._fastest is None:
            await self._turn_of(host, lambda: self._delay)
        else:
            self._gaps.setdefault(host, self._delay)
            self._floors.setdefault(host, self._fastest)
            used = await self._turn_of(host, lambda: self._gaps[host])
        if self._shared and (group := self._shared.group_of(host)):
            await self._turn_of(group, lambda: self._group_gap(group))
        return used

    def _group_gap(self, group: str) -> float:
        assert self._shared
        fixed = self._shared.intervals.get(group, self._shared.interval_s)
        return self._group_gaps.get(group, fixed)

    async def _turn_of(self, key: str, gap_now: Callable[[], float]) -> float:
        async with self._turn.setdefault(key, asyncio.Lock()):
            now = self._mono()
            start = max(now, self._next.get(key, now))
            while start > now:
                await self._sleep(start - now)
                now, start = start, max(start, self._next.get(key, start))  # `_hold` may move it
            gap = gap_now()  # as it is now, not when we queued
            self._next[key] = start + gap
            return gap

    def _adapt(self, host: str, gap: float, refused: bool, took: float) -> None:
        now = self._gaps[host]
        if refused:
            # Requests sent at the old pace may be refused together; they count once.
            if gap >= now:
                slower = max(gap, min(gap * 1.5, SLOWEST_DELAY_S))
                self._gaps[host] = self._floors[host] = slower
        elif took < QUICK_S:
            self._gaps[host] = max(now * 0.97, self._floors[host])

    def _adapt_group(self, host: str, sent_at: float, refused: bool) -> None:
        shared = self._shared
        group = shared.group_of(host) if shared else None
        if shared is None or shared.fastest_s is None or not group or not shared.adapts(group):
            return
        now = self._group_gap(group)
        if not refused:
            slowed = self._group_slowed.get(group)
            if slowed is None or self._mono() - slowed > SHARED_CAREFUL_S:
                self._group_gaps[group] = max(now * SHARED_FASTER, shared.fastest_s)
        elif sent_at >= self._group_slowed.get(group, sent_at):
            # Requests sent before the last slowing may be refused with it; they count once.
            self._group_gaps[group] = min(now * SHARED_SLOWER, shared.interval_s)
            self._group_slowed[group] = self._mono()

    def _hold(self, host: str, seconds: float, attempt: int) -> None:
        """After a 429: nothing more to the host's group for a while, longer each time."""
        if self._shared and (group := self._shared.group_of(host)):
            pause = min(self._shared.pause_s * 2**attempt, SHARED_PAUSE_CAP_S)
            until = self._mono() + max(seconds, pause)
            self._next[group] = max(self._next.get(group, 0.0), until)

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        json: Any = None,
        content: str | bytes | None = None,
    ) -> Response:
        """The response, or a `FetchError`: blocked (401, 403, 429), HTTP (4xx) or unreachable."""
        host = host_of(url)
        if not host or not url.lower().startswith(("http://", "https://")):
            raise FetchError(f"unusable URL: {url}")
        resp: httpx.Response | None = None
        error: Exception | None = None
        for attempt in range(self._retries + 1):
            # Paced outside the slot, or requests waiting for one slow host would hold every slot.
            used = await self._pace(host)
            retry_after = None
            try:
                async with self._slots:
                    sent = self._mono()
                    resp = await self._client_of(host).request(
                        method, url, params=params, headers=headers, json=json, content=content
                    )
            except (httpx.InvalidURL, httpx.UnsupportedProtocol) as exc:
                raise FetchError(f"unusable URL {url}: {exc}") from exc
            except httpx.TooManyRedirects as exc:  # asking again would only loop again
                raise UnreachableError(f"too many redirects for {url}") from exc
            except httpx.RequestError as exc:
                resp, error = None, exc
            else:
                status = resp.status_code
                if used is not None:
                    self._adapt(host, used, status in (429, 503), self._mono() - sent)
                self._adapt_group(host, sent, status in (429, 503))
                if status != 429 and status < 500:
                    break
                retry_after = resp.headers.get("Retry-After")
                if status == 429:
                    self._hold(host, backoff_s(attempt, retry_after), attempt)
            if attempt < self._retries:
                await self._sleep(backoff_s(attempt, retry_after))
        if resp is None:
            raise UnreachableError(f"{type(error).__name__}: {error} for {url}") from error
        return to_response(resp, url)
