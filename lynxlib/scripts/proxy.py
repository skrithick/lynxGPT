"""The proxy all of a script's browser traffic goes through, run by the parent for one script.

A script cannot reach into it. It resolves each name itself, refuses every address that is not
permitted and connects to the very address it checked, so a second DNS answer changes nothing.
It takes CONNECT (https and websockets) and plain http requests, one to a connection.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
from collections.abc import Awaitable, Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from types import TracebackType
from typing import Self
from urllib.parse import urlsplit

from lynxlib.core.log import get_logger
from lynxlib.fetch.addresses import in_domains, is_public, permitted

log = get_logger("scripts")

HEAD_LIMIT = 256 * 1024  # of a request's head and of a response's, as Chromium's
WEB_PORTS = frozenset({80, 443})  # any other only on the allowed domains
CONNECT_TIMEOUT_S = 15.0
IDLE_TIMEOUT_S = 120.0  # without a byte either way; a slow page keeps sending some
MAX_CONNECTIONS = 64  # served at a time; each may hold a socket to a server
MAX_WAITING = 512  # for a turn, or yet to ask; more are dropped
LOOKUP_THREADS = 8  # a proxy's own: slow name servers delay its script and nothing else
_HOP_HEADERS = frozenset(
    {b"connection", b"expect", b"keep-alive", b"proxy-authorization", b"proxy-connection"}
)
_TUNNEL_OPEN = b"HTTP/1.1 200 Connection established\r\n\r\n"
_TUNNEL_REFUSED = b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
_FAILURES = (
    OSError,
    TimeoutError,
    ValueError,
    asyncio.IncompleteReadError,
    asyncio.LimitOverrunError,
)

Resolver = Callable[[str, int], Awaitable[list[str]]]
_Pair = tuple[asyncio.StreamReader, asyncio.StreamWriter]


async def _response_head(reader: asyncio.StreamReader) -> bytes:
    """A response head with CRLF line ends; old servers send bare LF."""
    lines: list[bytes] = []
    size = 0
    while True:
        line = (await reader.readuntil(b"\n")).rstrip(b"\r\n")
        size += len(line) + 2
        if size > HEAD_LIMIT:
            raise ValueError("response head too long")
        if line:
            lines.append(line)
        elif lines:  # empty lines before the status line are skipped
            break
    return b"\r\n".join([*lines, b"", b""])


def _with_headers(head: bytes, connection: bytes) -> bytes:
    """The head without its hop-by-hop headers, and with `Connection: <connection>`."""
    line, *headers = head.removesuffix(b"\r\n\r\n").split(b"\r\n")
    kept = [h for h in headers if h.partition(b":")[0].strip().lower() not in _HOP_HEADERS]
    return b"\r\n".join([line, *kept, b"Connection: " + connection, b"", b""])


class Proxy:
    """`async with` it: listens on 127.0.0.1 at `port`, and on leaving drops every connection."""

    def __init__(
        self,
        allowed_domains: Sequence[str],
        private_hosts: Sequence[str],
        *,
        resolve: Resolver | None = None,
        connect_timeout_s: float = CONNECT_TIMEOUT_S,
        idle_timeout_s: float = IDLE_TIMEOUT_S,
        max_bytes: int | None = None,
    ) -> None:
        self._allowed = tuple(allowed_domains)
        self._private = tuple(private_hosts)
        self._resolve = resolve or self._look_up
        self._connect_s = connect_timeout_s
        self._idle_s = idle_timeout_s
        self._max_bytes = max_bytes  # of one connection, both ways; more resets it
        self._tasks: set[asyncio.Task[None]] = set()
        self._writers: set[asyncio.StreamWriter] = set()
        self._slots = asyncio.Semaphore(MAX_CONNECTIONS)
        self._closed = False
        self.port = 0

    async def __aenter__(self) -> Self:
        self._lookups = ThreadPoolExecutor(LOOKUP_THREADS, thread_name_prefix="lynx-dns")
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0, limit=HEAD_LIMIT)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._closed = True
        self._server.close()
        # A lookup that hangs is left to end by itself, unread.
        self._lookups.shutdown(wait=False, cancel_futures=True)
        writers = list(self._writers)
        for writer in writers:
            writer.transport.abort()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        # until the sockets are closed, not only told to
        await asyncio.gather(*(w.wait_closed() for w in writers), return_exceptions=True)

    async def _look_up(self, host: str, port: int) -> list[str]:
        found = await asyncio.get_running_loop().run_in_executor(
            self._lookups, socket.getaddrinfo, host, port, 0, socket.SOCK_STREAM
        )
        return [str(info[4][0]) for info in found]

    def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._closed or len(self._tasks) >= MAX_CONNECTIONS + MAX_WAITING:
            writer.transport.abort()
            return
        self._writers.add(writer)
        task = asyncio.create_task(self._serve(reader, writer))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writers = [writer]  # and the one to the server, once there is one
        turn = False
        try:
            async with asyncio.timeout(self._idle_s):
                head = await reader.readuntil(b"\r\n\r\n")
            # Only now, so that a connection opened ahead of its request takes no turn.
            async with asyncio.timeout(self._idle_s):
                turn = await self._slots.acquire()
            if not reader.at_eof():  # it may have given up while waiting
                await self._forward(head, reader, writer, writers)
        except _FAILURES as e:  # the browser sees the connection close: unreachable
            log.debug("proxy.dropped", "Connection dropped", error=repr(e))
        finally:
            try:
                await self._close(writers)
            finally:
                if turn:
                    self._slots.release()

    async def _close(self, writers: list[asyncio.StreamWriter]) -> None:
        """Close them, letting what is written be read, and abort what is not read in time.
        Until then they stay known, so that leaving the proxy finds them."""
        for writer in writers:
            writer.close()
        try:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(self._idle_s):
                    for writer in writers:
                        with contextlib.suppress(OSError):
                            await writer.wait_closed()
        finally:
            for writer in writers:
                writer.transport.abort()
                self._writers.discard(writer)

    async def _forward(
        self,
        head: bytes,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        writers: list[asyncio.StreamWriter],
    ) -> None:
        line, _, headers = head.partition(b"\r\n")
        method, target, version = line.split(b" ")
        tunnel = method == b"CONNECT"
        url = urlsplit(("//" if tunnel else "") + target.decode("ascii"))
        if not tunnel and url.scheme != "http":
            return
        host, port = url.hostname, url.port
        if port is None and not tunnel:
            port = 80
        if not host or not port:
            return
        try:
            up_reader, up_writer = await self._open(host, port)
        except (OSError, TimeoutError) as e:
            log.info("proxy.refused", "Not connected", host=host, port=port, error=str(e))
            if tunnel:
                writer.write(_TUNNEL_REFUSED)
                await writer.drain()
            return
        self._writers.add(up_writer)
        writers.append(up_writer)
        if tunnel:
            writer.write(_TUNNEL_OPEN)
            await self._relay((reader, up_writer), (up_reader, writer))
            return
        upgrade = any(h.lower().startswith(b"upgrade:") for h in headers.split(b"\r\n"))
        path = b"/" + b"".join(target.split(b"/", 3)[3:])
        request = b" ".join([method, path, version]) + b"\r\n" + headers
        up_writer.write(_with_headers(request, b"Upgrade" if upgrade else b"close"))
        await self._relay((reader, up_writer), (up_reader, writer), answer=True)

    async def _open(self, host: str, port: int) -> _Pair:
        """A connection to `host`, at an address checked here; OSError when there is none."""
        if port not in WEB_PORTS and not in_domains(host, self._allowed):
            raise OSError(f"port {port} is for the allowed domains only")
        error = OSError(f"{host} is not public")
        async with asyncio.timeout(self._connect_s):
            for address in await self._resolve(host, port):
                if not permitted(host, address, self._private):
                    continue
                if port == self.port and not is_public(address):
                    continue  # this proxy itself
                try:
                    return await asyncio.open_connection(address, port, limit=HEAD_LIMIT)
                except OSError as e:
                    error = e
        raise error

    async def _relay(self, up: _Pair, down: _Pair, *, answer: bool = False) -> None:
        """Pass bytes both ways until a side ends or both fall silent. With `answer`, what
        comes down starts with a response head, which is made to close the connection."""
        loop = asyncio.get_running_loop()
        last = loop.time()
        passed = 0

        async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            nonlocal last, passed
            while data := await reader.read(65536):
                last = loop.time()
                passed += len(data)
                if self._max_bytes is not None and passed > self._max_bytes:
                    # reset, so that what was cut short cannot pass for the whole
                    writer.transport.abort()
                    return
                writer.write(data)
                await writer.drain()
                last = loop.time()

        async def answered(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            while True:
                head = await _response_head(reader)
                status = head.split(b" ", 2)[1:2]
                if status == [b"101"] or not status or not status[0].startswith(b"1"):
                    break
                writer.write(head)  # an interim answer; the real one follows
            writer.write(head if status == [b"101"] else _with_headers(head, b"close"))
            await pipe(reader, writer)

        tasks = [
            asyncio.create_task(pipe(*up)),
            asyncio.create_task((answered if answer else pipe)(*down)),
        ]
        try:
            while (left := last + self._idle_s - loop.time()) > 0:
                done, _ = await asyncio.wait(tasks, timeout=left, return_when="FIRST_COMPLETED")
                for task in done:
                    with contextlib.suppress(*_FAILURES):
                        task.result()
                if done:
                    return
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
