"""An answer sent piece by piece, as server-sent events."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Any

from fastapi.responses import StreamingResponse

from lynxlib.core.errors import LynxError
from lynxlib.core.log import get_logger
from lynxlib.web.errors import public_message

log = get_logger("web")

type Event = tuple[str, Any]  # its name, and what goes out as JSON


def _encoded(name: str, data: Any) -> str:
    return f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


async def event_stream(events: AsyncGenerator[Event]) -> StreamingResponse:
    """Send each event as it comes.

    Waits for the first one, so whatever fails before it is an ordinary error with its status.
    After that the status is out: a failure becomes a last event, `error`, with the `code` and
    `message` of every other error. `events` is closed when the caller goes away.
    """
    try:
        first = await anext(events)
    except StopAsyncIteration:
        raise ValueError("a stream needs at least one event") from None

    async def body() -> AsyncGenerator[str]:
        async with aclosing(events):
            yield _encoded(*first)
            try:
                async for event in events:
                    yield _encoded(*event)
            except LynxError as exc:
                log.warning("api.stream_failed", "A stream ended in an error", code=exc.code)
                yield _encoded("error", {"code": exc.code, "message": public_message(exc)})
            except Exception as exc:
                log.error("api.unhandled", "Unhandled error in a stream", exc_info=exc)
                error = {"code": "internal", "message": "internal server error"}
                yield _encoded("error", error)

    # The type also keeps the compression from holding pieces back; the header does so in nginx.
    return StreamingResponse(
        body(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
