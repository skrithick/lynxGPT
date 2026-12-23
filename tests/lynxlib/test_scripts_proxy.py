"""The address rule and the proxy that applies it to a script's browser."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from script_site import write_script

from lynxlib.fetch.addresses import is_public
from lynxlib.scripts import executor, proxy
from lynxlib.scripts.proxy import Proxy
from lynxlib.scripts.settings import ScriptSettings

NOT_PUBLIC = [
    "127.0.0.1",
    "127.9.9.9",
    "10.1.2.3",
    "172.16.0.1",
    "192.168.1.1",
    "169.254.169.254",
    "100.64.0.1",
    "100.127.255.254",
    "0.0.0.0",
    "224.0.0.1",
    "239.255.255.250",
    "240.0.0.1",
    "255.255.255.255",
    "::",
    "::1",
    "::127.0.0.1",
    "fe80::1",
    "fe80::1%3",
    "fec0::1",
    "fc00::1",
    "fd12:3456::1",
    "ff02::1",
    "::ffff:127.0.0.1",
    "::ffff:10.0.0.1",
    "::ffff:100.64.0.1",
    "64:ff9b::7f00:1",  # NAT64 of 127.0.0.1
    "64:ff9b::a9fe:a9fe",  # NAT64 of 169.254.169.254
    "64:ff9b:1::808:808",  # a network's own NAT64 prefix
    "2002:7f00:1::1",  # 6to4 of 127.0.0.1
    "2002:c0a8:101::",  # 6to4 of 192.168.1.1
    "2001:0:4136:e378:8000:63bf:3fff:fdd2",  # Teredo
    "not-an-address",
    "",
]
PUBLIC = [
    "8.8.8.8",
    "93.184.215.14",
    "100.63.255.255",
    "100.128.0.1",
    "2606:4700:4700::1111",
    "::ffff:8.8.8.8",
    "64:ff9b::808:808",
]


@pytest.mark.parametrize("address", NOT_PUBLIC)
def test_addresses_that_are_not_public(address: str) -> None:
    assert not is_public(address)


@pytest.mark.parametrize("address", PUBLIC)
def test_public_addresses(address: str) -> None:
    assert is_public(address)


class Upstream:
    """A loopback server that keeps what it is sent and answers once a request head is in."""

    def __init__(self, answer: Sequence[bytes], pause_s: float = 0) -> None:
        self.answer = answer
        self.pause_s = pause_s
        self.seen = b""
        self.connections = 0
        self.closed = asyncio.Event()

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        with contextlib.suppress(OSError):
            while b"\r\n\r\n" not in self.seen and (data := await reader.read(65536)):
                self.seen += data
            for part in self.answer:
                await asyncio.sleep(self.pause_s)
                writer.write(part)
                await writer.drain()
            if b"Connection: close" not in self.seen:  # as a server does when asked to close
                while data := await reader.read(65536):
                    self.seen += data
        self.closed.set()
        writer.close()


@asynccontextmanager
async def upstream(answer: Sequence[bytes] = (), pause_s: float = 0) -> AsyncIterator[Any]:
    served = Upstream(answer, pause_s)
    server = await asyncio.start_server(served.serve, "127.0.0.1", 0)
    served.port = server.sockets[0].getsockname()[1]  # type: ignore[attr-defined]
    try:
        yield served
    finally:
        server.close()


def resolver(*addresses: str) -> Callable[[str, int], Awaitable[list[str]]]:
    async def resolve(host: str, port: int) -> list[str]:
        resolve.asked.append(host)  # type: ignore[attr-defined]
        return list(addresses)

    resolve.asked = []  # type: ignore[attr-defined]
    return resolve


async def send(running: Proxy, request: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    reader, writer = await asyncio.open_connection("127.0.0.1", running.port)
    writer.write(request.encode())
    await writer.drain()
    return reader, writer


async def ask(running: Proxy, request: str) -> bytes:
    """Everything the proxy answers until it closes the connection."""
    reader, writer = await send(running, request)
    try:
        async with asyncio.timeout(10):
            return await reader.read()
    except ConnectionError:
        return b""
    finally:
        writer.close()


def get(url: str) -> str:
    return f"GET {url} HTTP/1.1\r\nHost: x\r\nProxy-Connection: keep-alive\r\n\r\n"


def connect(authority: str) -> str:
    return f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n\r\n"


OK = b"HTTP/1.1 200 OK\r\nConnection: keep-alive\r\nContent-Length: 2\r\n\r\nhi"


@pytest.mark.parametrize(
    "address", ["127.0.0.1", "10.0.0.5", "::ffff:127.0.0.1", "64:ff9b::7f00:1"]
)
async def test_a_name_that_resolves_to_a_private_address_is_refused(address: str) -> None:
    async with upstream([OK]) as site, Proxy(["a.test"], [], resolve=resolver(address)) as running:
        url = f"http://a.test:{site.port}/x"
        assert await ask(running, get(url)) == b""  # closed: the browser calls that a failure
        tunnel = await ask(running, connect(f"a.test:{site.port}"))
        assert tunnel.startswith(b"HTTP/1.1 502 ")
        assert site.connections == 0


async def test_one_public_answer_among_private_ones_is_the_one_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dialled: list[str] = []

    async def open_connection(host: str, port: int, **kwargs: Any) -> Any:
        dialled.append(host)
        raise OSError("no network in tests")

    async with Proxy([], [], resolve=resolver("127.0.0.1", "8.8.8.8")) as running:
        client = await asyncio.open_connection("127.0.0.1", running.port)
        monkeypatch.setattr(asyncio, "open_connection", open_connection)
        client[1].write(connect("a.test:443").encode())
        assert (await client[0].read()).startswith(b"HTTP/1.1 502 ")
        client[1].close()
    assert dialled == ["8.8.8.8"]


async def test_a_named_private_host_is_reached_at_the_address_that_was_checked() -> None:
    resolve = resolver("127.0.0.1")
    async with upstream([OK]) as site, Proxy(["a.test"], ["A.test."], resolve=resolve) as running:
        answer = await ask(running, get(f"http://a.test:{site.port}/x?q=1"))
    assert resolve.asked == ["a.test"]  # type: ignore[attr-defined]
    head, _, body = answer.partition(b"\r\n\r\n")
    assert body == b"hi"
    assert b"Connection: close" in head
    assert b"keep-alive" not in head
    assert site.seen.startswith(b"GET /x?q=1 HTTP/1.1\r\n")
    assert b"Connection: close" in site.seen
    assert b"Proxy-Connection" not in site.seen


async def test_a_private_host_name_opens_no_other() -> None:
    resolve = resolver("127.0.0.1")
    async with upstream([OK]) as site, Proxy(["a.test"], ["a.test"], resolve=resolve) as running:
        assert await ask(running, get(f"http://sub.a.test:{site.port}/")) == b""
        assert site.connections == 0


async def test_other_ports_are_for_the_allowed_domains_only() -> None:
    hosts = ["a.test", "sub.a.test", "b.test"]
    async with (
        upstream([OK]) as site,
        Proxy(["a.test"], hosts, resolve=resolver("127.0.0.1")) as running,
    ):
        assert await ask(running, get(f"http://b.test:{site.port}/")) == b""
        assert site.connections == 0
        assert (await ask(running, get(f"http://sub.a.test:{site.port}/"))).endswith(b"hi")


@pytest.mark.parametrize("port", [80, 443])
async def test_web_ports_are_open_to_any_public_host(
    monkeypatch: pytest.MonkeyPatch, port: int
) -> None:
    dialled: list[tuple[str, int]] = []

    async def open_connection(host: str, at: int, **kwargs: Any) -> Any:
        dialled.append((host, at))
        raise OSError("no network in tests")

    async with Proxy(["a.test"], [], resolve=resolver("8.8.8.8")) as running:
        client = await asyncio.open_connection("127.0.0.1", running.port)
        monkeypatch.setattr(asyncio, "open_connection", open_connection)
        client[1].write(connect(f"elsewhere.test:{port}").encode())
        await client[0].read()
        client[1].close()
    assert dialled == [("8.8.8.8", port)]


async def test_the_proxy_does_not_connect_to_itself() -> None:
    async with Proxy(["127.0.0.1"], ["127.0.0.1"]) as running:
        answer = await ask(running, connect(f"127.0.0.1:{running.port}"))
    assert answer.startswith(b"HTTP/1.1 502 ")


async def test_a_tunnel_carries_both_ways() -> None:
    async with upstream([b"pong"]) as site, Proxy(["127.0.0.1"], ["127.0.0.1"]) as running:
        reader, writer = await send(running, connect(f"127.0.0.1:{site.port}"))
        assert await reader.readuntil(b"\r\n\r\n") == b"HTTP/1.1 200 Connection established\r\n\r\n"
        writer.write(b"ping\r\n\r\n")
        assert await reader.readexactly(4) == b"pong"
        writer.close()
        async with asyncio.timeout(5):
            await site.closed.wait()
    assert site.seen == b"ping\r\n\r\n"


async def test_a_plain_request_can_upgrade() -> None:
    switch = b"HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\n\r\n"
    async with upstream([switch]) as site, Proxy(["127.0.0.1"], ["127.0.0.1"]) as running:
        reader, writer = await send(
            running,
            f"GET http://127.0.0.1:{site.port}/ws HTTP/1.1\r\nHost: x\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n\r\n",
        )
        assert await reader.readexactly(len(switch)) == switch
        writer.write(b"frame")
        await writer.drain()
        writer.close()
        async with asyncio.timeout(5):
            await site.closed.wait()
    assert b"Connection: Upgrade\r\n" in site.seen
    assert site.seen.endswith(b"frame")


@pytest.mark.parametrize(
    "request_text",
    [
        "nonsense\r\n\r\n",
        "GET /origin-form HTTP/1.1\r\n\r\n",
        "GET https://127.0.0.1/ HTTP/1.1\r\n\r\n",
        "CONNECT 127.0.0.1 HTTP/1.1\r\n\r\n",
        "CONNECT 127.0.0.1:99999 HTTP/1.1\r\n\r\n",
        "GET http://[broken/ HTTP/1.1\r\n\r\n",
    ],
)
async def test_a_broken_request_is_dropped(request_text: str) -> None:
    async with Proxy(["127.0.0.1"], ["127.0.0.1"]) as running:
        assert await ask(running, request_text) == b""


async def test_the_heads_are_bounded() -> None:
    long = "X-Long: " + "a" * proxy.HEAD_LIMIT
    huge = f"HTTP/1.1 200 OK\r\n{long}\r\n\r\n".encode()
    async with upstream([huge]) as site, Proxy(["127.0.0.1"], ["127.0.0.1"]) as running:
        url = f"http://127.0.0.1:{site.port}/"
        assert await ask(running, f"GET {url} HTTP/1.1\r\n{long}\r\n\r\n") == b""
        assert site.connections == 0
        assert await ask(running, get(url)) == b""


async def test_a_connect_that_hangs_is_given_up(monkeypatch: pytest.MonkeyPatch) -> None:
    async def resolve(host: str, port: int) -> list[str]:
        await asyncio.Event().wait()
        return []

    async with Proxy([], [], resolve=resolve, connect_timeout_s=0.2) as running:
        assert (await ask(running, connect("a.test:443"))).startswith(b"HTTP/1.1 502 ")


async def test_silence_ends_a_connection_and_slowness_does_not() -> None:
    answer = [b"HTTP/1.1 200 OK\r\nContent-Length: 8\r\n\r\n", *[b"ab"] * 4]
    async with (
        upstream(answer, pause_s=0.2) as slow,
        upstream() as silent,
        Proxy(["127.0.0.1"], ["127.0.0.1"], idle_timeout_s=0.5) as running,
    ):
        assert (await ask(running, get(f"http://127.0.0.1:{slow.port}/"))).endswith(b"abababab")
        assert await ask(running, get(f"http://127.0.0.1:{silent.port}/")) == b""
        assert await ask(running, "GET") == b""  # nor may a request never come


async def test_closing_takes_every_connection_with_it() -> None:
    async with upstream() as site:
        async with Proxy(["127.0.0.1"], ["127.0.0.1"]) as running:
            reader, writer = await send(running, connect(f"127.0.0.1:{site.port}"))
            await reader.readuntil(b"\r\n\r\n")
            idle = await asyncio.open_connection("127.0.0.1", running.port)
        async with asyncio.timeout(5):
            await site.closed.wait()
            for end in (reader, idle[0]):
                with contextlib.suppress(ConnectionError):
                    assert await end.read() == b""
        with pytest.raises(OSError):
            await asyncio.open_connection("127.0.0.1", running.port)
        writer.close()
        idle[1].close()


@pytest.mark.parametrize("cancel", [False, True], ids=["finished", "cancelled"])
async def test_a_run_closes_its_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    ports: list[int] = []
    real = executor._command

    def command(*args: Any, **kwargs: Any) -> list[str]:
        ports.append(int(kwargs["proxy"].rpartition(":")[2]))
        return real(*args, **kwargs)

    monkeypatch.setattr(executor, "_command", command)
    body = "while True:\n        pass" if cancel else "return []"
    task = asyncio.create_task(
        executor.run_script(
            write_script(tmp_path, f"def scrape(ctx):\n    {body}\n"),
            site_url="http://127.0.0.1/",
            allowed_domains=["127.0.0.1"],
            mode="headless",
            settings=ScriptSettings(),
            timeout_s=60,
        )
    )
    async with asyncio.timeout(30):
        while not ports:  # noqa: ASYNC110
            await asyncio.sleep(0.05)
    if cancel:
        _, writer = await asyncio.open_connection("127.0.0.1", ports[0])
        writer.close()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        await task
    with pytest.raises(OSError):
        await asyncio.open_connection("127.0.0.1", ports[0])
