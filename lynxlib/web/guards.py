"""FastAPI dependencies and checks shared by route modules."""

from __future__ import annotations

import hmac
from collections.abc import Callable, Coroutine
from typing import Annotated, Any

from fastapi import Depends, Header, HTTPException, Request, Response
from fastapi.routing import APIRoute
from starlette.types import Message

from lynxlib.core.errors import Forbidden, TooManyRequests, Unauthorized
from lynxlib.deps import Deps


def get_deps(request: Request) -> Deps:
    deps: Deps = request.app.state.deps
    return deps


DepsDep = Annotated[Deps, Depends(get_deps)]


def require_admin_token(
    deps: DepsDep, x_admin_token: Annotated[str | None, Header()] = None
) -> None:
    """Guard a route with the `X-Admin-Token` header; without `ADMIN_TOKEN` the route is off."""
    expected = deps.settings.admin_token.get_secret_value()
    if not expected.strip():
        raise Forbidden("ADMIN_TOKEN is not set; this route is off")
    # Headers arrive decoded as latin-1, so encoding them that way gives back the bytes sent.
    # Bytes, because `compare_digest` refuses text that is not ASCII.
    if not hmac.compare_digest((x_admin_token or "").encode("latin-1"), expected.encode()):
        raise Unauthorized("admin token required")


def client_ip(request: Request, deps: Deps) -> str:
    """The caller's IP; X-Forwarded-For only when TRUST_PROXY_HEADERS says a proxy sets it.

    The LAST entry is used, the one the trusted proxy appended. Earlier entries are whatever the
    client sent, so it could pick a new address for every request and escape the rate limits.
    Start uvicorn with `proxy_headers=False`, or it rewrites the caller's address from this header
    itself for local peers, whatever the setting says.
    """
    if deps.settings.trust_proxy_headers:
        forwarded = ",".join(request.headers.getlist("x-forwarded-for"))
        last = forwarded.rsplit(",", 1)[-1].strip()
        if last:
            return last
    return request.client.host if request.client else "unknown"


async def enforce(deps: Deps, bucket: str, ident: str, limit: int, window_s: int) -> None:
    """Count one call against `ident`'s limit, and refuse it once the limit is passed."""
    allowed, retry_after = await deps.cache.hit(bucket, ident, limit, window_s)
    if not allowed:
        raise TooManyRequests(
            f"Too many requests. Try again in {retry_after} seconds.", retry_after=retry_after
        )


def limited_body(max_bytes: int) -> type[APIRoute]:
    """Routes that answer 413 to a larger body: `APIRouter(route_class=limited_body(65_536))`.

    It is refused while it arrives, before it is held in memory or parsed. A dependency could
    not do this: they run after the body was read.
    """

    class LimitedBodyRoute(APIRoute):
        def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
            handle = super().get_route_handler()

            async def limited(request: Request) -> Response:
                received = 0

                async def receive() -> Message:
                    nonlocal received
                    message = await request.receive()
                    # What arrives is counted: Content-Length may be missing or untrue.
                    received += len(message.get("body", b""))
                    if received > max_bytes:
                        # An HTTPException, which FastAPI passes on while it reads a body.
                        raise HTTPException(413, "The request is too large")
                    return message

                return await handle(Request(request.scope, receive))

            return limited

    return LimitedBodyRoute
