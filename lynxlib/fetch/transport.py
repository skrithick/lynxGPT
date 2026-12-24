"""An httpx transport that connects to public addresses only.

The address is checked where the connection is made, so neither a redirect nor a name that
resolves differently the second time gets past it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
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


class AsyncPublicTransport(httpx.AsyncHTTPTransport):
    """Raises `FetchError` for a host with no public address, unless `private_hosts` names it."""

    def __init__(
        self, *, max_connections: int, private_hosts: Iterable[str] = (), verify: bool = True
    ) -> None:
        # HTTP/1.1 only: some content networks answer 429 to many new HTTP/2 sessions.
        super().__init__(verify=verify, limits=httpx.Limits(max_connections=max_connections))
        # httpx has no public way to pass a backend; a test fails if this stops working.
        self._pool._network_backend = _PublicBackend(private_hosts)
