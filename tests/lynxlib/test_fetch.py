"""The fetch block: URL helpers, the client's politeness and errors, and prefetch."""

from __future__ import annotations

import asyncio
import gc
import importlib
import itertools
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from lynxlib.core import log as core_log
from lynxlib.core.errors import LynxError
from lynxlib.core.log import bind
from lynxlib.deps import Settings
from lynxlib.fetch import (
    BlockedError,
    DisallowedError,
    Fetcher,
    FetchError,
    FetchSettings,
    HttpError,
    UnreachableError,
    absolute_url,
    host_of,
    is_allowed_host,
    prefetch,
)

Handler = Callable[[httpx.Request], httpx.Response]


def _settings(**values: object) -> FetchSettings:
    return FetchSettings(_env_file=None, **values)


def _fetcher(
    handler: Handler,
    sleeps: list[float] | None = None,
    settings: FetchSettings | None = None,
    **kw: Any,
) -> Fetcher:
    """A client on a mock transport whose sleeps are recorded, not slept."""
    record = sleeps if sleeps is not None else []
    kw.setdefault("allowed_domains", ["x.test"])
    kw.setdefault("delay_s", 0)
    return Fetcher(
        settings or _settings(),
        transport=httpx.MockTransport(handler),
        sleep=record.append,
        **kw,
    )


def _ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, text="ok")


# --- URLs ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "host"),
    [
        ("https://Docs.Acme.com:8443/x", "docs.acme.com"),
        ("acme.com/path", "acme.com"),
        ("/just/a/path", ""),
        ("http://[bad", ""),
    ],
)
def test_host_of(url: str, host: str) -> None:
    assert host_of(url) == host


@pytest.mark.parametrize(
    ("url", "allowed", "ok"),
    [
        ("https://docs.acme.com/x", ["acme.com"], True),
        ("https://acme.com/x", ["https://acme.com:443"], True),
        ("https://evilacme.com/x", ["acme.com"], False),
        ("https://acme.com.evil.io/", ["acme.com"], False),
        ("/rel", ["acme.com"], False),
        ("https://acme.com", ["", "other.org"], False),
    ],
)
def test_is_allowed_host(url: str, allowed: list[str], ok: bool) -> None:
    assert is_allowed_host(url, allowed) is ok


@pytest.mark.parametrize(
    ("href", "expected"),
    [
        ("/docs/1", "https://acme.com/docs/1"),
        (" page ", "https://acme.com/page"),
        ("https://other.com/x", "https://other.com/x"),
        ("", None),
        (None, None),
        ("  ", None),
        ("javascript:void(0)", None),
        ("MAILTO:a@b.c", None),
        ("tel:123", None),
    ],
)
def test_absolute_url(href: str | None, expected: str | None) -> None:
    assert absolute_url("https://acme.com/about", href) == expected


def test_malformed_link_is_none() -> None:
    assert absolute_url("https://a.test/", "http://[bad") is None


# --- settings -----------------------------------------------------------------------------


def test_default_settings() -> None:
    s = _settings()
    assert (s.fetch_delay_s, s.fetch_per_host, s.fetch_retries) == (1.0, 1, 3)
    assert (s.fetch_timeout_s, s.fetch_verify_tls) == (30.0, True)
    assert s.fetch_user_agent.startswith("Mozilla/5.0 (Windows NT 10.0; Win64; x64)")
    assert issubclass(Settings, FetchSettings)


@pytest.mark.parametrize(
    ("name", "value"),
    [("fetch_per_host", 0), ("fetch_delay_s", -1), ("fetch_retries", -1), ("fetch_timeout_s", 0)],
)
def test_unusable_settings_are_refused(name: str, value: int) -> None:
    with pytest.raises(ValidationError, match=name):
        _settings(**{name: value})


@pytest.mark.parametrize("kw", [{"per_host": 0}, {"delay_s": -1.0}])
def test_unusable_overrides_are_refused(kw: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="per_host"):
        _fetcher(_ok, **kw)


# --- client -------------------------------------------------------------------------------


def test_domain_not_allowed() -> None:
    with pytest.raises(FetchError, match=r"domain not allowed: evil\.example") as ei:
        _fetcher(_ok).get("http://evil.example/x")
    assert "http://evil.example/x" in str(ei.value)
    assert (ei.value.status, ei.value.http_status) == (None, 502)


def test_any_host_without_a_domain_list() -> None:
    with _fetcher(_ok, allowed_domains=None) as fetcher:
        assert fetcher.get("http://anywhere.example/").text == "ok"


def test_an_empty_domain_list_allows_nothing() -> None:
    with pytest.raises(FetchError, match="domain not allowed"):
        _fetcher(_ok, allowed_domains=[]).get("http://x.test/")


def test_redirect_to_disallowed_host_is_blocked() -> None:
    reached: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        reached.append(request.url.host)
        if request.url.host == "a.test":
            return httpx.Response(302, headers={"Location": "https://evil.example/x"})
        return httpx.Response(200, text="should not get here")

    with pytest.raises(FetchError, match="domain not allowed"):
        _fetcher(handler, allowed_domains=["a.test"]).get("https://a.test/start")
    assert reached == ["a.test"]


def test_a_refused_host_has_its_own_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://evil.example/x"})

    for url in ("https://evil.example/x", "https://a.test/start"):  # asked for, and redirected to
        with pytest.raises(DisallowedError) as ei:
            _fetcher(handler, allowed_domains=["a.test"]).get(url)
        assert (ei.value.code, ei.value.status) == ("fetch", None)


def test_allowed_redirect_reports_the_final_url() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/old":
            return httpx.Response(301, headers={"Location": "/new"})
        return httpx.Response(200, text="moved")

    assert _fetcher(handler).get("http://x.test/old").url == "http://x.test/new"


def _redirect_a_to(target: str) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/a":
            return httpx.Response(302, headers={"Location": target})
        return httpx.Response(200)

    return handler


def test_a_redirect_within_a_host_is_paced() -> None:
    sleeps: list[float] = []
    fetcher = _fetcher(_redirect_a_to("/b"), sleeps, delay_s=5, monotonic=lambda: 0.0)
    fetcher.get("http://x.test/a")
    assert sleeps == [5.0]


def test_a_redirect_to_another_host_is_paced_against_that_host() -> None:
    now = [0.0]
    sleeps: list[float] = []
    fetcher = _fetcher(
        _redirect_a_to("http://y.test/b"),
        sleeps,
        allowed_domains=None,
        delay_s=5,
        monotonic=lambda: now[0],
    )
    fetcher.get("http://y.test/")
    now[0] = 2.0
    fetcher.get("http://x.test/a")  # x.test is new; y.test was last started at 0
    assert sleeps == [3.0]


def test_a_plain_request_is_paced_once() -> None:
    sleeps: list[float] = []
    fetcher = _fetcher(_ok, sleeps, delay_s=5, monotonic=lambda: 0.0)
    for _ in range(3):
        fetcher.get("http://x.test/")
    assert sleeps == [5.0, 10.0]


def test_a_redirect_loop_is_not_retried() -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return httpx.Response(302, headers={"Location": "/loop"})

    sleeps: list[float] = []
    with pytest.raises(UnreachableError, match=r"TooManyRedirects.*http://x\.test/loop"):
        _fetcher(handler, sleeps).get("http://x.test/loop")
    assert len(asked) == 21  # the request and the 20 hops httpx follows
    assert sleeps == []


@pytest.mark.parametrize(("per_host", "http2"), [(1, True), (2, False)])
def test_http2_only_when_a_host_gets_one_request_at_a_time(
    monkeypatch: pytest.MonkeyPatch, per_host: int, http2: bool
) -> None:
    built: list[dict[str, Any]] = []
    real = httpx.Client

    def client(**kwargs: Any) -> httpx.Client:
        built.append(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(httpx, "Client", client)
    _fetcher(_ok, per_host=per_host).close()
    assert built[0]["http2"] is http2


def test_json_with_a_byte_order_mark() -> None:
    body = b'\xef\xbb\xbf{"a": 1}'
    fetcher = _fetcher(lambda r: httpx.Response(200, content=body))
    assert fetcher.get_json("http://x.test/") == {"a": 1}


def test_retry_503_then_success_and_backoff() -> None:
    n = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal n
        n += 1
        if n < 3:
            return httpx.Response(503, headers={"Retry-After": "7"} if n == 2 else {})
        return httpx.Response(200, json={"ok": True})

    sleeps: list[float] = []
    assert _fetcher(handler, sleeps).get_json("http://x.test/a") == {"ok": True}
    assert n == 3
    assert sleeps == [1.0, 7.0]


def test_backoff_and_retry_after_are_capped() -> None:
    replies = iter([httpx.Response(429, headers={"Retry-After": "600"})])
    sleeps: list[float] = []
    fetcher = _fetcher(
        lambda r: next(replies, httpx.Response(503)), sleeps, _settings(fetch_retries=7)
    )
    with pytest.raises(UnreachableError):
        fetcher.get("http://x.test/")
    assert sleeps == [60.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0]


def test_retry_exhausted_503_unreachable() -> None:
    sleeps: list[float] = []
    fetcher = _fetcher(lambda r: httpx.Response(503), sleeps, _settings(fetch_retries=2))
    with pytest.raises(UnreachableError, match=r"HTTP 503 for http://x\.test/down") as ei:
        fetcher.get("http://x.test/down")
    assert ei.value.status == 503
    assert sleeps == [1.0, 2.0]


@pytest.mark.parametrize(
    ("status", "error"),
    [(401, BlockedError), (403, BlockedError), (429, BlockedError), (404, HttpError)],
)
def test_blocked_and_http_errors(status: int, error: type[FetchError]) -> None:
    fetcher = _fetcher(lambda r: httpx.Response(status))
    with pytest.raises(error, match=rf"{status} for http://x\.test/p") as ei:
        fetcher.get("http://x.test/p")
    assert ei.value.status == status
    assert isinstance(ei.value, LynxError)
    assert ei.value.http_status == 502


def test_transport_error_unreachable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("nope")

    sleeps: list[float] = []
    with pytest.raises(UnreachableError, match=r"ConnectError: nope for http://x\.test/") as ei:
        _fetcher(handler, sleeps).get("http://x.test/")
    assert ei.value.status is None
    assert sleeps == [1.0, 2.0, 4.0]


@pytest.mark.parametrize(
    "url", ["http://[bad", "http://x.test:port/", "ftp://x.test/file", "/just/a/path"]
)
def test_an_unusable_url_is_not_retried(url: str) -> None:
    sleeps: list[float] = []
    # The real transport: it is what refuses these, before any connection.
    with (
        Fetcher(_settings(), sleep=sleeps.append, delay_s=0) as fetcher,
        pytest.raises(FetchError) as ei,
    ):
        fetcher.get(url)
    assert url in str(ei.value)
    assert sleeps == []


def test_response_fields_and_user_agent() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["user-agent"])
        return httpx.Response(
            200, text="hi", headers={"X-A": "b", "Content-Type": "Text/HTML; charset=utf-8"}
        )

    settings = _settings(fetch_user_agent="agent/1")
    r = _fetcher(handler, settings=settings).post("http://x.test/p", json={"a": 1})
    assert (r.status, r.text, r.headers["x-a"], r.url) == (200, "hi", "b", "http://x.test/p")
    assert (r.content_type, r.http_version) == ("text/html", "HTTP/1.1")
    assert seen == ["agent/1"]


def test_params_headers_and_bodies_are_sent() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[str(request.url), request.headers["x-k"], request.content.decode()],
        )

    fetcher = _fetcher(handler)
    got = fetcher.get_json("http://x.test/q", params={"n": 1}, headers={"X-K": "v"})
    assert got == ["http://x.test/q?n=1", "v", ""]
    sent = fetcher.post_json("http://x.test/f", data={"a": "1"}, headers={"X-K": "w"})
    assert sent == ["http://x.test/f", "w", "a=1"]


def test_bytes_and_text_of_a_body() -> None:
    pdf = b"%PDF-1.7\n\x00\xff\xfe binary"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/doc.pdf":
            return httpx.Response(200, content=pdf, headers={"Content-Type": "application/pdf"})
        return httpx.Response(
            200,
            content="café".encode("latin-1"),
            headers={"Content-Type": "text/html; charset=latin-1"},
        )

    fetcher = _fetcher(handler)
    r = fetcher.get("http://x.test/doc.pdf")
    assert (r.content, r.content_type) == (pdf, "application/pdf")
    page = fetcher.get("http://x.test/page")
    assert (page.text, page.encoding) == ("café", "latin-1")


def test_per_host_delay() -> None:
    now = [100.0]
    starts: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        starts.append(now[0])
        return httpx.Response(200)

    def sleep(seconds: float) -> None:
        now[0] += seconds

    fetcher = Fetcher(
        _settings(fetch_delay_s=2.0),
        transport=httpx.MockTransport(handler),
        sleep=sleep,
        monotonic=lambda: now[0],
    )
    for _ in range(3):
        fetcher.get("http://x.test/")
    assert [b - a for a, b in itertools.pairwise(starts)] == [2.0, 2.0]
    before = now[0]
    fetcher.get("http://y.test/")
    assert now[0] == before


def test_parallel_requests_to_one_host_keep_their_distance() -> None:
    lock = threading.Lock()
    waits: list[float] = []
    together = threading.Barrier(3, timeout=5)  # breaks unless all three hold a slot at once

    def handler(request: httpx.Request) -> httpx.Response:
        together.wait()
        return httpx.Response(200)

    def sleep(seconds: float) -> None:
        with lock:
            waits.append(seconds)

    fetcher = Fetcher(
        _settings(),
        transport=httpx.MockTransport(handler),
        per_host=3,
        delay_s=0.2,
        sleep=sleep,
        monotonic=lambda: 0.0,  # time stands still, so each wait is the reserved start
    )
    threads = [threading.Thread(target=fetcher.get, args=("http://x.test/",)) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not together.broken
    assert sorted(waits) == pytest.approx([0.2, 0.4])


def test_a_retry_wait_keeps_its_slot() -> None:
    order: list[str] = []
    waiting = threading.Event()
    others = threading.Thread(target=lambda: fetcher.get("http://x.test/second"))

    def handler(request: httpx.Request) -> httpx.Response:
        order.append(request.url.path)
        return httpx.Response(503 if len(order) == 1 else 200)

    def sleep(seconds: float) -> None:
        others.start()
        waiting.wait(0.05)  # gives the other request the chance to jump the queue
        assert order == ["/first"]

    fetcher = Fetcher(_settings(), transport=httpx.MockTransport(handler), delay_s=0, sleep=sleep)
    fetcher.get("http://x.test/first")
    others.join()
    assert order == ["/first", "/first", "/second"]


# --- prefetch -----------------------------------------------------------------------------


async def test_prefetch_keeps_order_and_delivers_errors() -> None:
    release = threading.Event()

    def work(n: int) -> int:
        if n == 0:
            assert release.wait(5)  # the first item finishes last
        if n == 2:
            raise ValueError("boom")
        if n == 3:
            release.set()
        return n * 10

    seen: list[tuple[int, int | str]] = []
    async for item, future in prefetch(range(5), work, workers=4):
        assert future.done()
        try:
            seen.append((item, future.result()))
        except ValueError as exc:
            seen.append((item, str(exc)))
    assert seen == [(0, 0), (1, 10), (2, "boom"), (3, 30), (4, 40)]


async def test_prefetch_takes_a_limited_number_of_items_ahead() -> None:
    taken: list[int] = []

    def source() -> Any:
        for n in range(20):
            taken.append(n)
            yield n

    async for item, _ in prefetch(source(), str, workers=3):
        assert len(taken) <= item + 6


async def test_closing_prefetch_stops_starting_work(monkeypatch: pytest.MonkeyPatch) -> None:
    pools: list[ThreadPoolExecutor] = []

    def pool(workers: int) -> ThreadPoolExecutor:
        pools.append(ThreadPoolExecutor(workers))
        return pools[-1]

    # The package exports the function under the module's name, hence the import by path.
    module = importlib.import_module("lynxlib.fetch.prefetch")
    monkeypatch.setattr(module, "ThreadPoolExecutor", pool)
    started: list[int] = []
    running = threading.Semaphore(0)
    release = threading.Event()

    def work(n: int) -> None:
        started.append(n)
        if n:
            running.release()
            assert release.wait(5)

    pairs = prefetch(range(100), work, workers=2)
    try:
        async for _ in pairs:
            break
        for _ in range(2):  # items 1 and 2 hold both workers; item 3 is queued
            assert await asyncio.to_thread(running.acquire, timeout=5)
        await pairs.aclose()
    finally:
        release.set()
    pools[0].shutdown()  # joins the threads, so anything still queued has run by now
    assert sorted(started) == [0, 1, 2]


async def test_closing_prefetch_leaves_no_unretrieved_errors() -> None:
    def fail(n: int) -> None:
        raise ValueError(n)

    loop = asyncio.get_running_loop()
    reported: list[dict[str, Any]] = []
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _, context: reported.append(context))
    try:
        pairs = prefetch(range(10), fail, workers=2)
        async for _ in pairs:
            break  # neither this error nor a later one is ever read
        await pairs.aclose()
        del pairs, _
        gc.collect()
    finally:
        loop.set_exception_handler(previous)
    assert reported == []


async def test_prefetch_threads_see_the_callers_log_fields() -> None:
    def work(_: int) -> object:
        return core_log._ctx.get().get("request_id")

    with bind(request_id="r1"):
        assert [f.result() async for _, f in prefetch([1], work)] == ["r1"]


def test_a_retry_after_that_is_no_number_is_ignored() -> None:
    # A superscript two counts as a digit but cannot be read as a number.
    replies = iter([httpx.Response(429, headers={"Retry-After": b"\xb2"})])
    sleeps: list[float] = []
    fetcher = _fetcher(lambda r: next(replies, httpx.Response(200)), sleeps)
    assert fetcher.get("http://x.test/").status == 200
    assert sleeps == [1.0]
