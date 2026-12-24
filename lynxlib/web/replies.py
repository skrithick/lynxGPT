"""JSON answers that a browser may keep, and need not be sent twice."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from fastapi import Request, Response


def versioned_json(
    request: Request, version: str, make: Callable[[], Any], *, max_age_s: int
) -> Response:
    """The JSON of `make()`, or a 304 without calling it when the caller has this `version`.

    `version` must change whenever the answer to the same URL could. Only the caller's own browser
    may keep the answer, for `max_age_s` seconds without asking again.
    """
    etag = f'W/"{version}"'
    headers = {
        "ETag": etag,
        "Cache-Control": f"private, max-age={max_age_s}",
        # Another person signing in on the same browser must not get the answer from its cache.
        "Vary": "Authorization",
    }
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    body = json.dumps(make(), ensure_ascii=False, separators=(",", ":"))
    return Response(body, media_type="application/json", headers=headers)
