"""The async client: its pace, its errors, the addresses it connects to, and what reads replies."""

from __future__ import annotations

import asyncio
import gzip
import socket
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

import lynxlib.fetch.transport as transport_module
from lynxlib.fetch import (
    AsyncFetcher,
    BlockedError,
    FetchError,
    FetchSettings,
    HttpError,
    SharedPace,
    UnreachableError,
    build,
    canonical_url,
    expect,
    read_pages,
    registrable_domain,
    sitemap_urls,
    split_url,
)
from lynxlib.fetch.addresses import resolve

DELAY_S, FASTEST_S = 0.25, 0.04


def group_of(host: str) -> str | None:
    """a.s1.test and b.s1.test are on the same servers."""
    return host.partition(".")[2] if host.endswith((".s1.test", ".s2.test")) else None


SHARED = SharedPace(group_of, interval_s=0.5, pause_s=15.0)


def settings(**values: Any) -> FetchSettings:
    return FetchSettings(_env_file=None, **{"fetch_retries": 2, **values})


def client(replies: list[Any], sleeps: list[float] | None = None, **kw: Any) -> AsyncFetcher:
    """Gives the replies in turn, the last one again and again. Sleeps are recorded, not slept."""

    def reply(_request: httpx.Request) -> httpx.Response:
        answer = replies.pop(0) if len(replies) > 1 else replies[0]
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer) if isinstance(answer, int) else answer

    async def sleep(seconds: float) -> None:
        if sleeps is not None:
            sleeps.append(seconds)

    kw = {
        "delay_s": DELAY_S, "fastest_s": FASTEST_S, "shared": SHARED,
        "sleep": sleep, "monotonic": lambda: 0.0, **kw,
    }  # fmt: skip
    return AsyncFetcher(settings(), transport=httpx.MockTransport(reply), **kw)


# --- requests and errors ------------------------------------------------------------------


async def test_passing_trouble_is_retried() -> None:
    http = client([503, httpx.ConnectError("x"), httpx.Response(200, json={"a": 1})])
    assert await http.get_json("https://a.com") == {"a": 1}


@pytest.mark.parametrize(
    ("status", "error"),
    [(401, BlockedError), (403, BlockedError), (429, BlockedError), (404, HttpError),
     (500, UnreachableError)],
)  # fmt: skip
async def test_what_a_status_means(status: int, error: type[FetchError]) -> None:
    with pytest.raises(error) as caught:
        await client([status]).get_text("https://a.com")
    assert caught.value.status == status


@pytest.mark.parametrize("url", ["", "nonsense", "https://", "ftp://a.com/x"])
async def test_an_unusable_url_is_a_fetch_error(url: str) -> None:
    with pytest.raises(FetchError):
        await client([200]).get_text(url)


async def test_a_redirect_loop_is_not_retried() -> None:
    sleeps: list[float] = []
    loop = httpx.Response(302, headers={"Location": "https://a.com/"})
    with pytest.raises(UnreachableError, match="too many redirects"):
        await client([loop], sleeps).get_text("https://a.com/")
    assert sleeps == []


async def test_a_page_that_is_not_json() -> None:
    for body in (b"<html>", b'{"a": "\xff"}'):
        with pytest.raises(FetchError, match="not JSON") as caught:
            await client([httpx.Response(200, content=body)]).get_json("https://a.com")
        assert caught.value.status == 200


async def test_json_is_read_as_utf8_whatever_charset_the_site_names() -> None:
    headers = {"Content-Type": "application/json; charset=iso-8859-1"}
    for start in (b"", b"\xef\xbb\xbf"):
        body = start + '{"place": "Zürich"}'.encode()
        http = client([httpx.Response(200, content=body, headers=headers)])
        assert await http.get_json("https://a.com") == {"place": "Zürich"}


async def test_what_is_sent() -> None:
    asked: list[httpx.Request] = []

    def reply(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(200, json={}, headers={"Set-Cookie": "s=1", "X-One": "1"})

    http = AsyncFetcher(
        settings(fetch_user_agent="Reader/1"), delay_s=0, transport=httpx.MockTransport(reply)
    )
    await http.get_json("https://a.com/x", {"p": 2}, {"X-Two": "2"})
    await http.post_json("https://a.com/x", {"q": "é"}, {"X-Two": "3"})
    answer = await http.request(
        "POST", "https://a.com/y", content="a=1&b=2", headers={"Content-Type": "text/x"}
    )
    await http.aclose()
    first, second, third = asked
    assert (str(first.url), first.headers["X-Two"]) == ("https://a.com/x?p=2", "2")
    assert first.headers["User-Agent"] == "Reader/1"
    assert "Cookie" not in first.headers
    assert second.headers["Cookie"] == "s=1"
    assert (second.method, second.content) == ("POST", '{"q":"é"}'.encode())
    assert (third.content, third.headers["Content-Type"]) == (b"a=1&b=2", "text/x")
    assert (answer.status, answer.url, answer.headers["x-one"]) == (200, "https://a.com/y", "1")


@pytest.mark.parametrize("kw", [{"delay_s": -1}, {"parallel": 0}])
def test_unusable_arguments_are_refused(kw: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="parallel must be"):
        AsyncFetcher(settings(), **kw)


# --- pace ---------------------------------------------------------------------------------


async def test_requests_to_one_host_are_spaced_and_others_do_not_wait() -> None:
    sleeps: list[float] = []
    http = client([200], sleeps, intervals={"a.com": 2.0})
    await asyncio.gather(*(http.get_text("https://www.a.com") for _ in range(2)))
    await http.get_text("https://b.com")
    assert sleeps == [2.0]


async def test_without_a_fastest_pace_the_delay_stays_as_it_is() -> None:
    now, starts = 0.0, []

    async def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    def reply(_r: httpx.Request) -> httpx.Response:
        starts.append(now)
        return httpx.Response(429 if len(starts) == 3 else 200)

    http = AsyncFetcher(
        settings(), transport=httpx.MockTransport(reply), sleep=sleep, monotonic=lambda: now
    )
    for _ in range(5):
        await http.get_text("https://a.com")
    assert starts == [0, 1, 2, 3, 4, 5]  # FETCH_DELAY_S


async def test_callers_that_give_up_hold_no_place_in_the_queue() -> None:
    http = AsyncFetcher(
        settings(),
        intervals={"a.com": 0.1},
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, text="page")),
    )
    loop = asyncio.get_running_loop()
    until = loop.time() + 0.25

    async def page() -> str | None:
        try:
            async with asyncio.timeout_at(until):
                return await http.get_text("https://a.com")
        except TimeoutError:
            return None

    pages = await asyncio.gather(*(page() for _ in range(50)))
    assert 1 <= sum(p is not None for p in pages) <= 4
    started = loop.time()
    await http.get_text("https://a.com")
    assert loop.time() - started < 1


async def test_only_so_many_requests_are_in_flight_and_none_while_waiting() -> None:
    now, most = 0, 0

    async def reply(request: httpx.Request) -> httpx.Response:
        nonlocal now, most
        now, most = now + 1, max(most, now + 1)
        await asyncio.sleep(0.01)
        now -= 1
        return httpx.Response(503 if request.url.host == "down.com" else 200)

    async def sleep(seconds: float) -> None:
        await asyncio.sleep(60 if seconds >= 1 else 0)  # the wait for a retry never ends

    http = AsyncFetcher(
        settings(), delay_s=0, parallel=2, transport=httpx.MockTransport(reply), sleep=sleep
    )
    stuck = [asyncio.create_task(http.get_text("https://down.com")) for _ in range(4)]
    async with asyncio.timeout(10):
        await asyncio.gather(*(http.get_text(f"https://{n}.com") for n in range(6)))
    assert most == 2
    for task in stuck:
        task.cancel()
    await asyncio.gather(*stuck, return_exceptions=True)


async def test_hosts_on_the_same_servers_share_a_pace() -> None:
    sleeps: list[float] = []
    http = client([200], sleeps)
    await http.get_text("https://a.s1.test/x")
    await http.get_text("https://b.s1.test/x")
    await http.get_text("https://c.s2.test/x")
    assert sleeps == [SHARED.interval_s]


async def test_a_429_holds_back_the_other_hosts_on_the_servers() -> None:
    sleeps: list[float] = []
    http = client([429, 200], sleeps)
    await http.get_text("https://a.s1.test/x")
    sleeps.clear()
    await http.get_text("https://b.s1.test/x")
    assert sum(sleeps) >= SHARED.pause_s
    sleeps.clear()
    await http.get_text("https://c.s2.test/x")
    assert sleeps == []


async def test_the_pace_of_shared_servers_adapts_between_its_limits() -> None:
    shared = SharedPace(group_of, 0.5, 15.0, fastest_s=0.1, intervals={"s2.test": 1.0})
    now, asked = 0.0, 0

    async def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    def reply(request: httpx.Request) -> httpx.Response:
        nonlocal asked
        asked += 1
        return httpx.Response(429 if refusing and asked % 2 else 200)

    http = AsyncFetcher(
        settings(), delay_s=0, shared=shared,
        transport=httpx.MockTransport(reply), sleep=sleep, monotonic=lambda: now,
    )  # fmt: skip

    async def pace(host: str, count: int) -> float:
        """Seconds between the last two of `count` requests, to two hosts in turn."""
        starts = []
        for n in range(count):
            await http.get_text(f"https://{'ab'[n % 2]}.{host}/x")
            starts.append(now)
        return starts[-1] - starts[-2]

    refusing = False
    assert await pace("s1.test", 2) == pytest.approx(0.5, rel=0.02)
    assert await pace("s1.test", 300) == pytest.approx(0.1)
    assert await pace("s2.test", 300) == 1.0  # fixed
    refusing = True
    await http.get_text("https://a.s1.test/x")
    refusing = False
    assert await pace("s1.test", 300) == pytest.approx(0.125)  # the old pace doesn't come back
    refusing = True
    for _ in range(20):
        await http.get_text("https://a.s1.test/x")
    refusing = False
    assert await pace("s1.test", 3) == pytest.approx(0.5)  # and never slower than the safe one


async def test_shared_servers_are_tried_faster_again_some_minutes_after_a_refusal() -> None:
    now = 0.0

    async def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    http = client(
        [429, 200], sleep=sleep, monotonic=lambda: now, delay_s=0, fastest_s=None,
        shared=SharedPace(group_of, 0.5, 15.0, fastest_s=0.1),
    )  # fmt: skip

    async def seconds_for(count: int) -> float:
        start = now
        for _ in range(count):
            await http.get_text("https://a.s1.test/x")
        return now - start

    await seconds_for(1)
    assert await seconds_for(300) == pytest.approx(150, rel=0.02)  # 0.5 s each
    await seconds_for(300)
    assert await seconds_for(100) == pytest.approx(10, rel=0.02)


async def test_a_host_that_answers_quickly_is_read_faster_until_it_refuses() -> None:
    http = client([*[httpx.Response(200)] * 100, 429, 200])
    for _ in range(100):
        await http.get_text("https://a.com")
    assert http._gaps["a.com"] == FASTEST_S
    for _ in range(100):  # the first is refused, and the old pace doesn't come back
        await http.get_text("https://a.com")
    assert http._gaps["a.com"] == pytest.approx(FASTEST_S * 1.5)


async def test_refusals_of_the_same_moment_slow_a_host_down_once() -> None:
    http = client([200])
    await http.get_text("https://a.com")
    gap = http._gaps["a.com"]
    for _ in range(5):
        http._adapt("a.com", gap, True, 0.1)
    assert http._gaps["a.com"] == pytest.approx(gap * 1.5)


async def test_a_refusal_never_makes_a_slow_pace_faster() -> None:
    http = client([429, 200], delay_s=5.0)
    await http.get_text("https://a.com")
    assert http._gaps["a.com"] == 5.0


async def test_a_host_that_answers_slowly_is_not_read_faster() -> None:
    now = 0.0

    async def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    def slow(_r: httpx.Request) -> httpx.Response:
        nonlocal now
        now += 5
        return httpx.Response(200)

    http = AsyncFetcher(
        settings(), delay_s=DELAY_S, fastest_s=FASTEST_S,
        transport=httpx.MockTransport(slow), sleep=sleep, monotonic=lambda: now,
    )  # fmt: skip
    for _ in range(20):
        await http.get_text("https://a.com")
    assert http._gaps["a.com"] == DELAY_S


# --- addresses ----------------------------------------------------------------------------


@pytest.fixture
async def server() -> AsyncIterator[tuple[int, list[str]]]:
    """Answers on 127.0.0.1; /away leads to another name."""
    asked: list[str] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        asked.append(head.split()[1])
        away = f"302 Found\r\nLocation: http://other.example.com:{port}/secret"
        status = away if asked[-1] == "/away" else "200 OK"
        writer.write(f"HTTP/1.1 {status}\r\nContent-Length: 2\r\n\r\nok".encode())
        await writer.drain()
        writer.close()

    listening = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = listening.sockets[0].getsockname()[1]
    yield port, asked
    listening.close()


def names(monkeypatch: pytest.MonkeyPatch, addresses: dict[str, list[str]]) -> list[str]:
    """Makes names resolve to these addresses, and lists what was looked up."""
    calls: list[str] = []

    def getaddrinfo(host: str, port: int, *_a: object, **_kw: object) -> list[Any]:
        calls.append(host)
        if host not in addresses:
            raise socket.gaierror(11001, "getaddrinfo failed")
        return [(0, 0, 0, "", (a, port)) for a in addresses[host]]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    return calls


async def test_a_name_that_leads_to_this_machine_is_refused_when_connecting(
    monkeypatch: pytest.MonkeyPatch, server: tuple[int, list[str]]
) -> None:
    """Also proves that httpx still takes our network backend."""
    port, asked = server
    calls = names(monkeypatch, {"www.example.com": ["127.0.0.1"], "2130706433": ["127.0.0.1"]})
    http = AsyncFetcher(settings(), delay_s=0)
    for host in ("www.example.com", "2130706433"):
        with pytest.raises(FetchError, match="not on the public internet"):
            await http.get_text(f"http://{host}:{port}/")
    await http.aclose()
    assert calls == ["www.example.com", "2130706433"]  # not worth a second try
    assert asked == []


async def test_a_private_host_that_is_named_is_read_but_not_what_it_redirects_to(
    monkeypatch: pytest.MonkeyPatch, server: tuple[int, list[str]]
) -> None:
    port, asked = server
    names(monkeypatch, {n: ["127.0.0.1"] for n in ("www.example.com", "other.example.com")})
    http = AsyncFetcher(settings(), delay_s=0, private_hosts=["www.example.com"])
    assert await http.get_text(f"http://www.example.com:{port}/") == "ok"
    with pytest.raises(FetchError, match=r"other\.example\.com is not on the public internet"):
        await http.get_text(f"http://www.example.com:{port}/away")
    await http.aclose()
    assert asked == ["/", "/away"]


async def test_only_the_public_addresses_of_a_name_are_tried(
    monkeypatch: pytest.MonkeyPatch, server: tuple[int, list[str]]
) -> None:
    port, asked = server
    names(monkeypatch, {"www.example.com": ["127.0.0.1", "8.8.8.8"]})
    http = AsyncFetcher(settings(), delay_s=0)
    # the tests' own network guard stops the connection to the public one
    with pytest.RaisesGroup(pytest.RaisesExc(RuntimeError, match=r"8\.8\.8\.8")):
        await http.get_text(f"http://www.example.com:{port}/")
    await http.aclose()
    assert asked == []


async def test_a_name_that_does_not_resolve_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = names(monkeypatch, {})

    async def sleep(_s: float) -> None: ...

    http = AsyncFetcher(settings(fetch_retries=1), sleep=sleep)
    with pytest.raises(UnreachableError, match="cannot resolve"):
        await http.get_text("https://gone.example.com/")
    await http.aclose()
    assert len(calls) == 2


async def test_resolve_puts_ipv4_first(monkeypatch: pytest.MonkeyPatch) -> None:
    names(monkeypatch, {"a.com": ["2606:4700::1", "8.8.8.8", "8.8.8.8"]})
    assert await resolve("a.com", 443) == ["8.8.8.8", "2606:4700::1"]
    assert await resolve("gone.com", 443) == []


# --- URLs ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "canonical"),
    [
        ("HTTPS://A.com/x?utm_source=1&b=2&a=1#top", "https://a.com/x?a=1&b=2"),
        (" https://a.com ", "https://a.com/"),
        ("https://a.com/X?b=2&b=1&&GCLID=3&utm%5Fid=4", "https://a.com/X?b=2&b=1"),
        ("https://a.com:443/x?page=8", "https://a.com:443/x?page=8"),
    ],
)
def test_canonical_url(url: str, canonical: str) -> None:
    assert canonical_url(url) == canonical


def test_registrable_domain() -> None:
    assert registrable_domain("https://shop.acme.co.in/x") == "acme.co.in"
    assert registrable_domain("http://127.0.0.1:80/") == "127.0.0.1"
    assert registrable_domain("http://[bad") == ""


def test_split_url() -> None:
    parts, host, segments = split_url(" https://A.com:8443//en/x/?q=1 ")
    assert (parts.query, host, segments) == ("q=1", "a.com", ["en", "x"])
    parts, host, segments = split_url("http://[bad")
    assert (parts.geturl(), host, segments) == ("", "", [])


# --- replies ------------------------------------------------------------------------------


def test_expect() -> None:
    assert expect({"items": [1]}, "items", list) == [1]
    for reply in ({"items": None}, {}, [], None):
        with pytest.raises(FetchError, match="unexpected reply: no list `items`"):
            expect(reply, "items", list)


def test_build_leaves_out_malformed_items() -> None:
    items = [{"n": 1}, {}, None, {"n": "x"}, {"n": 0}]
    assert build(items, lambda i: int(i["n"]) or None) == [1]


async def test_read_pages() -> None:
    async def get(offset: int) -> tuple[list[Any], int]:
        return list(range(offset, min(offset + 2, 5))), 5

    assert await read_pages(get, 2, 100) == ([0, 1, 2, 3, 4], 5, True)
    assert await read_pages(get, 2, 4) == ([0, 1, 2, 3], 5, False)

    async def short(offset: int) -> tuple[list[Any], int]:
        return ([1, 2], 5) if offset == 0 else ([], 5)

    assert await read_pages(short, 2, 100) == ([1, 2], 5, False)

    async def none(_offset: int) -> tuple[list[Any], int]:
        return [], 0

    assert await read_pages(none, 2, 100) == ([], 0, True)


def test_sitemap_urls() -> None:
    index = b"<sitemapindex><loc>https://a.com/1?a&amp;b</loc>"
    assert sitemap_urls(index, max_bytes=1000) == (["https://a.com/1?a&b"], True)
    pages = b"<urlset><loc>\n <![CDATA[ https://a.com/1 ]]></loc><loc>https://a.com/2</loc>"
    urls = ["https://a.com/1", "https://a.com/2"]
    for body in (pages, gzip.compress(pages)):
        assert sitemap_urls(body, max_bytes=1000) == (urls, False)
    assert sitemap_urls(gzip.compress(pages), max_bytes=50) == (urls[:1], False)
    assert sitemap_urls(b"\x1f\x8bbroken", max_bytes=1000) == ([], False)


# --- many hosts ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("per_host", "sent"), [(False, [None, "a=1", "a=1; b=1"]), (True, [None, None, "a=1"])]
)
async def test_cookies_per_host_stay_with_the_host_that_was_asked(
    per_host: bool, sent: list[str | None]
) -> None:
    asked: list[httpx.Request] = []

    def reply(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(200, headers={"Set-Cookie": f"{request.url.host[0]}=1; Domain=x.com"})

    http = AsyncFetcher(
        settings(), delay_s=0, cookies_per_host=per_host, transport=httpx.MockTransport(reply)
    )
    for host in ("a.x.com", "b.x.com", "a.x.com"):
        await http.request("GET", f"https://{host}/")
    await http.aclose()
    assert [r.headers.get("Cookie") for r in asked] == sent


async def test_a_host_keeps_its_connection_while_it_is_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Also when a reply takes longer than unused connections are kept."""
    monkeypatch.setattr(transport_module, "KEEP_OPEN_S", 0.2)
    closed = asyncio.Event()

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                slow = b"/slow" in await reader.readuntil(b"\r\n\r\n")
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\no")
                await asyncio.sleep(0.6 if slow else 0)
                writer.write(b"k")
        except asyncio.IncompleteReadError:  # the client closed it
            closed.set()
        finally:
            writer.close()

    listening = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = listening.sockets[0].getsockname()[1]
    opened = names(monkeypatch, {n: ["127.0.0.1"] for n in ("a.example.com", "b.example.com")})
    a, b = (f"http://{n}.example.com:{port}" for n in "ab")
    http = AsyncFetcher(settings(), delay_s=0, private_hosts=["a.example.com", "b.example.com"])
    for url in (a, b, a, b):
        assert await http.get_text(url) == "ok"
    assert opened == ["a.example.com", "b.example.com"]
    slow = asyncio.create_task(http.get_text(f"{a}/slow"))
    await asyncio.sleep(0.4)
    assert await http.get_text(b) == "ok"
    assert await slow == "ok"
    closed.clear()
    await asyncio.sleep(0.3)
    await http.get_text(b)  # and now nobody has used a's for long enough
    async with asyncio.timeout(5):
        await closed.wait()
    await http.aclose()
    listening.close()
