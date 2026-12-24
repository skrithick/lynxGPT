"""A polite synchronous HTTP client, safe to share between threads."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Self

import httpx

from lynxlib.core.errors import LynxError
from lynxlib.core.log import get_logger
from lynxlib.fetch.settings import FetchSettings
from lynxlib.fetch.urls import host_of, is_allowed_host

log = get_logger("fetch")

BACKOFF_BASE_S = 1.0
BACKOFF_CAP_S = 30.0
RETRY_AFTER_CAP_S = 60.0


class FetchError(LynxError):
    """A page could not be fetched; `status` is the site's answer, if it gave one."""

    code = "fetch"
    http_status = 502

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class HttpError(FetchError):
    code = "fetch_http"


class BlockedError(FetchError):
    code = "fetch_blocked"


class DisallowedError(FetchError):
    """The URL, or a redirect of it, is outside `allowed_domains`; nothing was sent there."""


class UnreachableError(FetchError):
    code = "fetch_unreachable"


@dataclass(frozen=True)
class Response:
    status: int
    url: str  # after redirects
    content: bytes
    headers: dict[str, str]  # names in lowercase
    http_version: str
    encoding: str

    @property
    def text(self) -> str:
        return self.content.decode(self.encoding, errors="replace")

    @property
    def content_type(self) -> str:
        return self.headers.get("content-type", "").partition(";")[0].strip().lower()

    def json(self) -> Any:
        return json.loads(self.text.removeprefix("\ufeff"))


def backoff_s(attempt: int, retry_after: str | None) -> float:
    """How long to wait after a failed attempt, the first being 0."""
    seconds = (retry_after or "").strip()
    if seconds.isdecimal():  # `isdigit` also takes "\u00b2", which is no number
        return min(float(seconds), RETRY_AFTER_CAP_S)
    return min(BACKOFF_BASE_S * 2.0**attempt, BACKOFF_CAP_S)


def to_response(resp: httpx.Response, url: str) -> Response:
    """The answer to a request for `url`, or the `FetchError` that its status stands for."""
    code = resp.status_code
    if code in (401, 403, 429):
        raise BlockedError(f"blocked with HTTP {code} for {url}", code)
    if code >= 500:
        raise UnreachableError(f"HTTP {code} for {url}", code)
    if code >= 400:
        raise HttpError(f"HTTP {code} for {url}", code)
    return Response(
        code,
        str(resp.url),
        resp.content,
        dict(resp.headers),
        resp.http_version,
        resp.encoding or "utf-8",
    )


class Fetcher:
    """Retrying client that limits and spaces the requests to each host.

    With `allowed_domains`, neither a request nor any redirect may leave them. A redirect to
    another host keeps that host's delay but takes none of its `per_host` slots.
    """

    def __init__(
        self,
        settings: FetchSettings,
        *,
        allowed_domains: Iterable[str] | None = None,
        delay_s: float | None = None,
        per_host: int | None = None,
        transport: httpx.BaseTransport | None = None,
        trust_env: bool = True,  # False: no proxy or certificates from the environment
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._delay = settings.fetch_delay_s if delay_s is None else delay_s
        self._per_host = settings.fetch_per_host if per_host is None else per_host
        if self._delay < 0 or self._per_host < 1:
            raise ValueError("per_host must be at least 1 and delay_s not negative")
        self._retries = settings.fetch_retries
        self._allowed = None if allowed_domains is None else list(allowed_domains)
        self._sleep = sleep
        self._mono = monotonic
        self._client = httpx.Client(
            # Parallel streams on one HTTP/2 connection are not thread-safe in httpcore.
            http2=self._per_host == 1,
            follow_redirects=True,
            timeout=settings.fetch_timeout_s,
            verify=settings.fetch_verify_tls,
            headers={"User-Agent": settings.fetch_user_agent},
            transport=transport,
            trust_env=trust_env,
            event_hooks={"request": [self._before_request]},
        )
        self._slots: dict[str, threading.Semaphore] = {}
        self._next_start: dict[str, float] = {}
        self._meta = threading.Lock()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def get(
        self,
        url: str,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> Response:
        return self._send("GET", url, params=params, headers=headers)

    def get_json(
        self,
        url: str,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        return self.get(url, params, headers).json()

    def post(
        self,
        url: str,
        json: Any = None,
        data: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> Response:
        return self._send("POST", url, json=json, data=data, headers=headers)

    def post_json(
        self,
        url: str,
        json: Any = None,
        data: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        return self.post(url, json, data, headers).json()

    def _check_allowed(self, url: str) -> None:
        if self._allowed is not None and not is_allowed_host(url, self._allowed):
            raise DisallowedError(f"domain not allowed: {host_of(url)} for {url}")

    def _before_request(self, request: httpx.Request) -> None:
        """Runs for every attempt and redirect hop: each is checked, then paced."""
        url = str(request.url)
        self._check_allowed(url)
        self._pace(host_of(url))

    def _slot_for(self, host: str) -> threading.Semaphore:
        with self._meta:
            return self._slots.setdefault(host, threading.Semaphore(self._per_host))

    def _pace(self, host: str) -> None:
        """Reserve the next start time for the host, then wait for it without the lock."""
        with self._meta:
            now = self._mono()
            start = max(now, self._next_start.get(host, now))
            self._next_start[host] = start + self._delay
        if start > now:
            self._sleep(start - now)

    def _send(self, method: str, url: str, **kwargs: Any) -> Response:
        self._check_allowed(url)
        host = host_of(url)
        if not host:  # httpx would escape a broken address and go looking for it
            raise FetchError(f"unusable URL: {url}")
        status: int | None = None
        error: Exception | None = None
        resp: httpx.Response | None = None
        with self._slot_for(host):  # held through the retry waits
            for attempt in range(self._retries + 1):
                retry_after = None
                try:
                    resp = self._client.request(method, url, **kwargs)
                except (httpx.InvalidURL, httpx.UnsupportedProtocol) as e:
                    raise FetchError(f"unusable URL {url}: {e}") from e
                except httpx.TooManyRedirects as e:  # asking again would only loop again
                    raise UnreachableError(f"{type(e).__name__}: {e} for {url}") from e
                except httpx.RequestError as e:
                    resp, error, status = None, e, None
                else:
                    status = resp.status_code
                    if status != 429 and status < 500:
                        break
                    retry_after = resp.headers.get("Retry-After")
                if attempt < self._retries:
                    log.warning("fetch.retry", "Retrying", url=url, status=status, attempt=attempt)
                    self._sleep(backoff_s(attempt, retry_after))
        if resp is None:
            raise UnreachableError(f"{type(error).__name__}: {error} for {url}") from error
        return to_response(resp, url)
