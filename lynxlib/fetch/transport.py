"""An httpx transport that connects to public addresses only.

The address is checked where the connection is made, so neither a redirect nor a name that
resolves differently the second time gets past it.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterable
from itertools import takewhile
from ssl import SSLContext
from typing import Any

import httpcore
import httpx

from lynxlib.fetch.addresses import permitted, resolve
from lynxlib.fetch.client import FetchError


class _PublicBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, private_hosts: Iterable[str]) -> None:
        self._real = httpcore.AnyIOBackend()
        self._private = tuple(private_hosts)

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109  (httpcore's signature)
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        try:
            async with asyncio.timeout(timeout):
                found = await resolve(host, port)
        except TimeoutError as exc:
            raise httpcore.ConnectTimeout(f"no address for {host} in time") from exc
        if not found:  # may pass, so it is retried like a failed connection
            raise httpcore.ConnectError(f"cannot resolve {host}")
        addresses = [a for a in found if permitted(host, a, self._private)]
        if not addresses:
            raise FetchError(f"address not allowed: {host} is not on the public internet")
        error: Exception | None = None
        for address in addresses:
            try:
                return await self._real.connect_tcp(
                    address, port, timeout, local_address, socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                error = exc
        raise error or httpcore.ConnectError(f"no address for {host}")

    async def sleep(self, seconds: float) -> None:
        await self._real.sleep(seconds)


KEEP_OPEN_S = 30.0  # how long an unused connection stays open
KEEP_OPEN = 10  # and how many of a host: each one is looked at again for every request to it


class _Host(httpx.AsyncHTTPTransport):
    """The connections to one host."""

    def __init__(self, ssl: SSLContext, max_connections: int, private_hosts: Iterable[str]) -> None:
        # HTTP/1.1 only: some content networks answer 429 to many new HTTP/2 sessions.
        limits = httpx.Limits(
            max_connections=max_connections,
            max_keepalive_connections=KEEP_OPEN,
            keepalive_expiry=KEEP_OPEN_S,
        )
        super().__init__(verify=ssl, limits=limits)
        # httpx has no public way to pass a backend; a test fails if this stops working.
        self._pool._network_backend = _PublicBackend(private_hosts)
        self.starting = 0  # requests that have no reply yet
        self.used = 0.0

    def unused(self) -> bool:
        """False while a reply's body is still being read, too."""
        return not self.starting and all(
            c.is_idle() or c.is_closed() for c in self._pool.connections
        )


class AsyncPublicTransport(httpx.AsyncBaseTransport):
    """Raises `FetchError` for a host with no public address, unless `private_hosts` names it.

    Each host has a pool of its own, of up to `max_connections`: httpx looks through all connections
    of a pool several times for each request, which with 200 hosts takes most of the processor.
    """

    def __init__(
        self, *, max_connections: int, private_hosts: Iterable[str] = (), verify: bool = True
    ) -> None:
        self._ssl = httpx.create_ssl_context(verify=verify)
        self._max = max_connections
        self._private = tuple(private_hosts)
        self._hosts: dict[str, _Host] = {}  # the longest unused first

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        name, now = request.url.host, time.monotonic()
        host = self._hosts.pop(name, None) or _Host(self._ssl, self._max, self._private)
        self._hosts[name] = host
        host.used = now
        host.starting += 1
        try:
            await self._close_unused(now)
            return await host.handle_async_request(request)
        finally:
            host.starting -= 1

    async def _close_unused(self, now: float) -> None:
        """Without this, every host ever asked would keep its connections until the end."""
        old = list(takewhile(lambda h: now - h[1].used > KEEP_OPEN_S, self._hosts.items()))
        closing = [self._hosts.pop(name) for name, host in old if host.unused()]
        for host in closing:
            await host.aclose()

    async def aclose(self) -> None:
        while self._hosts:
            await self._hosts.popitem()[1].aclose()
