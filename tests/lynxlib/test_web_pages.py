"""A folder of pages: what is served, and the headers that go with it."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from lynxlib.web.errors import install_error_handlers
from lynxlib.web.pages import SHARED, Pages


@pytest.fixture
async def client(tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    folder = tmp_path / "pages"
    (folder / "desk").mkdir(parents=True)
    (folder / "index.html").write_text("<p>home", encoding="utf-8")
    (folder / "desk" / "index.html").write_text("<p>desk", encoding="utf-8")
    (folder / "app.js").write_text("1", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("secret", encoding="utf-8")
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/api/items")
    def items() -> list[str]:
        return []

    app.mount("/site", Pages(folder))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def test_pages_and_their_headers(client: httpx.AsyncClient) -> None:
    for path, text in (("/site/", "<p>home"), ("/site/desk/", "<p>desk")):
        page = await client.get(path)
        assert (page.status_code, page.text) == (200, text)
        assert page.headers["content-type"].startswith("text/html")
        assert "default-src 'self'" in page.headers["content-security-policy"]
        assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
        assert page.headers["x-frame-options"] == "DENY"
        assert page.headers["x-content-type-options"] == "nosniff"
        assert page.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    moved = await client.get("/site/desk")
    assert (moved.status_code, moved.headers["location"]) == (307, "http://test/site/desk/")


async def test_a_script_runs_and_is_checked_for_changes(client: httpx.AsyncClient) -> None:
    script = await client.get("/site/app.js")
    assert script.headers["content-type"].startswith("text/javascript")
    assert script.headers["cache-control"] == "no-cache"
    again = await client.get("/site/app.js", headers={"If-None-Match": script.headers["etag"]})
    assert (again.status_code, again.headers["cache-control"]) == (304, "no-cache")


async def test_nothing_outside_the_folder_is_served(client: httpx.AsyncClient) -> None:
    for path in ("/site/../secret.txt", "/site/%2e%2e/secret.txt", "/site/none.html"):
        reply = await client.get(path)
        assert reply.status_code == 404
        assert reply.json()["error"]["code"] == "not_found"


async def test_other_routes_are_left_alone(client: httpx.AsyncClient) -> None:
    assert "content-security-policy" not in (await client.get("/api/items")).headers
    assert (await client.get("/api/items/")).status_code == 307


def test_a_missing_folder_is_told_at_once(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="does not exist"):
        Pages(tmp_path / "none")


async def test_the_shared_files_are_served() -> None:
    app = FastAPI()
    app.mount("/ui", Pages(SHARED))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        for name in ("base.css", "dom.js", "session.js", "icons.svg", "fonts/inter.woff2"):
            assert (await c.get(f"/ui/{name}")).status_code == 200, name
