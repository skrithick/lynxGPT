"""One log line for each request to the API, for monitoring: never who asked, or for what."""

from __future__ import annotations

import secrets
import time
from collections.abc import Collection

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from lynxlib.core.log import bind, get_logger

log = get_logger("web")


def _pattern(scope: Scope) -> str:
    """The declared route, such as `/api/shop/items/{id}`: the path itself may be private."""
    # A route in an included router knows only its own part; FastAPI keeps the whole here.
    whole = scope.get("fastapi", {}).get("effective_route_context")
    return getattr(whole or scope.get("route"), "path", None) or "unknown"


class RequestLog:
    """Logs `web.request` with the route's pattern, the status and the time taken.

    What a request logs on its way carries the same `request_id`, and as `app` the prefix it is
    mounted under. That is one of `names`, or "server": anybody can ask for any path.
    """

    def __init__(self, app: ASGIApp, names: Collection[str] = ()) -> None:
        self._app = app
        self._names = names

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            await self._app(scope, receive, send)
            return
        started = time.monotonic()
        status, first = 500, None

        async def sending(message: Message) -> None:
            nonlocal status, first
            if message["type"] == "http.response.start":
                status = message["status"]
            elif first is None and message.get("body"):
                first = time.monotonic() - started
            await send(message)

        name = scope["path"].split("/")[2]
        app = name if name in self._names else "server"
        with bind(app=app, request_id=secrets.token_hex(4)):
            try:
                await self._app(scope, receive, sending)
            finally:
                log.info(
                    "web.request",
                    "Handled a request",
                    method=scope["method"],
                    route=_pattern(scope),
                    status=status,
                    seconds=round(time.monotonic() - started, 3),
                    first_byte_s=None if first is None else round(first, 3),
                )
