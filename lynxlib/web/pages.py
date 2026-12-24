"""A folder of web pages, served with headers that keep injected text harmless."""

from __future__ import annotations

import mimetypes
from pathlib import Path

from starlette.responses import Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

# What the pages of all apps share: base.css, dom.js, session.js, icons and fonts. Mount it at /ui.
SHARED = Path(__file__).parent / "ui"

_HEADERS = {
    "Cache-Control": "no-cache",  # asked again each time, and answered with a 304
    # Pages may show text from anywhere: whatever slips through must not run or load anything.
    "Content-Security-Policy": (
        "default-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self';"
        " frame-ancestors 'none'"
    ),
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}


class Pages(StaticFiles):
    """The files of `directory`; a folder's address, ending in `/`, gives its `index.html`.

    Inline scripts and styles, and anything from another host, are refused by the browser.
    """

    def __init__(self, directory: Path) -> None:
        super().__init__(directory=directory, html=True)
        # Windows may say text/plain, which no browser runs as a script.
        mimetypes.add_type("text/javascript", ".js")

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers.update(_HEADERS)
        return response
