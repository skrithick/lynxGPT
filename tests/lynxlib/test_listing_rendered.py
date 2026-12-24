"""The pool of rendered pages: a real Chromium against a server on this machine."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from collections.abc import AsyncIterator, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, ClassVar
from urllib.parse import parse_qs, urlsplit

import pytest
from test_scripts_browser import missing_browser

from lynxlib.fetch import BlockedError, FetchError, HttpError, UnreachableError
from lynxlib.listing.rendered import PagePool
from lynxlib.listing.source import Reply

_MISSING = missing_browser()
needs_browser = pytest.mark.skipif(bool(_MISSING), reason=str(_MISSING))

TOTAL = 23

# The list comes from a POST request, as on most single-page sites.
APP = """<html><body><div id="root"></div><script>
const list = page => fetch('/api/list', {method: 'POST',
  body: JSON.stringify({filter: {page, limit: 5}}),
  headers: {'content-type': 'application/json', 'x-site': 'acme'}}).then(r => r.json());
fetch('/api/small');
list(0).then(d => document.getElementById('root').innerHTML =
  d.items.map(e => '<li><a href="/event/' + e.id + '">' + e.name + '</a></li>').join(''));
</script></body></html>"""

LOAD_MORE = """<html><body><header><button>Load more</button></header>
<ul id="list"></ul><a id="all" href="#all">Show all concerts</a>
<button id="more">Load more events</button><script>
let n = 0;
const add = () => { for (let i = 0; i < 4 && n < 10; i++, n++) document.getElementById('list')
  .insertAdjacentHTML('beforeend', '<li>Concert number ' + (5000 + n) + '</li>');
  if (n >= 10) document.getElementById('more').remove(); };
document.getElementById('more').onclick = () => setTimeout(add, 150);
add();
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    asked: ClassVar[list[tuple[str, str]]] = []  # path, body

    def log_message(self, format: str, *args: object) -> None:
        return

    def _send(self, body: str, kind: str = "text/html", status: int = 200) -> None:
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        self.asked.append((self.path, ""))
        path = urlsplit(self.path).path
        port = self.server.server_address[1]
        if path == "/app":
            self._send(APP)
        elif path == "/api/small":
            self._send('{"ok": true}', "application/json")
        elif path == "/more":
            self._send(LOAD_MORE)
        elif path == "/plain":
            self._send("<h1>Life at Acme</h1>")
        elif path == "/framed":
            self._send("<h1>Outer</h1><iframe src='/plain'></iframe><img src='/picture'>")
        elif path == "/leaves":
            other = f"http://127.0.0.2:{port}/plain"
            self._send(f"<h1>Here</h1><script>location.href = '{other}'</script>")
        elif path == "/check":
            self._send("<h1>Please verify you are human</h1>")
        elif path == "/blocked":
            self._send("no", status=403)
        elif path == "/away":
            self.send_response(302)
            self.send_header("Location", parse_qs(urlsplit(self.path).query)["to"][0])
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self._send("", status=404)

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers["Content-Length"])).decode()
        self.asked.append((self.path, raw))
        if self.headers.get("x-site") != "acme":
            self._send("{}", "application/json", 400)
            return
        wanted = json.loads(raw)["filter"]
        start = 7000 + wanted["page"] * wanted["limit"]
        items = [
            {"id": n, "name": f"Concert number {n}"}
            for n in range(start, min(start + wanted["limit"], 7000 + TOTAL))
        ]
        reply: dict[str, Any] = {"totalCount": TOTAL, "items": items}
        self._send(json.dumps(reply), "application/json")


@pytest.fixture(scope="module")
def site() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    # The same site at an address that the pool does not open.
    closed = ThreadingHTTPServer(("127.0.0.2", port), Handler)
    for each in (server, closed):
        threading.Thread(target=each.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{port}"
    for each in (server, closed):
        each.shutdown()
        each.server_close()


@pytest.fixture(scope="module")
async def pool() -> AsyncIterator[PagePool]:
    found = PagePool(
        parallel=2, user_agent="TestBot/1.0", locale="en-GB", private_hosts=["127.0.0.1"]
    )
    yield found
    await found.aclose()


@pytest.fixture(autouse=True)
def _forget() -> None:
    Handler.asked.clear()


@pytest.mark.browser
@needs_browser
async def test_the_pages_own_request_is_kept_and_repeated(site: str, pool: PagePool) -> None:
    async with pool.page(site) as page:
        await page.open(f"{site}/app")
        [source] = await page.frames()
        assert source.url == f"{site}/app"
        assert "Concert number 7004" in source.html
        assert f"{site}/api/small" in page.requests  # but its reply says nothing worth keeping
        [reply] = source.replies
        assert (reply.method, reply.url) == ("POST", f"{site}/api/list")
        assert reply.headers == {"content-type": "application/json", "x-site": "acme"}
        assert reply.data["totalCount"] == TOTAL
        body = json.dumps({"filter": {"page": 4, "limit": 5}})
        last = await page.fetch(Reply(reply.url, reply.method, body, None, reply.headers))
        assert [e["id"] for e in last["items"]] == [7020, 7021, 7022]
        with pytest.raises(HttpError) as refused:
            await page.fetch(Reply(reply.url, "POST", body, None))
        assert refused.value.status == 400
        with pytest.raises(FetchError):
            await page.fetch(Reply(f"{site}/plain", "GET", None, None))  # not JSON


@pytest.mark.browser
@needs_browser
async def test_load_more(site: str, pool: PagePool) -> None:
    async with pool.page(site, nouns="events?|concerts?") as page:
        await page.open(f"{site}/more")
        assert await page.more(1, 0) == "Show all concerts"
        assert await page.more(1, 1) == "Load more events"  # not the one in the header
        assert "Concert number 5007" in (await page.frames())[0].html
        assert await page.more(2, 1) == "Load more events"
        assert "Concert number 5009" in (await page.frames())[0].html
        assert await page.more(3, 1) is None
    async with pool.page(site) as page:  # without the nouns
        await page.open(f"{site}/more")
        assert await page.more(1, 0) == "Load more events"


@pytest.mark.browser
@needs_browser
async def test_frames_blocks_and_errors(site: str, pool: PagePool) -> None:
    async with pool.page(site) as page:
        await page.open(f"{site}/framed")
        assert [f.url for f in await page.frames()] == [f"{site}/framed", f"{site}/plain"]
        assert "/picture" not in [path for path, _ in Handler.asked]
        with pytest.raises(BlockedError, match="403"):
            await page.open(f"{site}/blocked")
        with pytest.raises(HttpError, match="404"):
            await page.open(f"{site}/missing")
        await page.open(f"{site}/check")
        with pytest.raises(BlockedError, match="bot check"):
            await page.frames()


@pytest.mark.browser
@needs_browser
async def test_a_crash_is_recovered_from(site: str, pool: PagePool) -> None:
    async with pool.page(site) as page:
        await page.open(f"{site}/plain")
    assert pool._browser is not None
    await pool._browser.close()  # as a crash would leave it
    async with pool.page(site) as page:
        await page.open(f"{site}/plain")
        assert "Life at Acme" in (await page.frames())[0].html


@pytest.mark.browser
@needs_browser
async def test_without_a_sandbox_where_there_is_none_and_never_with_secrets(
    site: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from playwright.async_api import BrowserType, Error

    launches: list[dict[str, Any]] = []
    real = BrowserType.launch

    async def launch(self: Any, **kwargs: Any) -> Any:
        launches.append(kwargs)
        if kwargs["chromium_sandbox"]:
            raise Error("No usable sandbox!")
        return await real(self, **kwargs)

    monkeypatch.setattr(BrowserType, "launch", launch)
    monkeypatch.setenv("SOME_API_KEY", "secret")
    pool = PagePool(parallel=1, user_agent="TestBot/1.0", private_hosts=["127.0.0.1"])
    try:
        async with pool.page(site) as page:
            await page.open(f"{site}/plain")
    finally:
        await pool.aclose()
    assert [kw["chromium_sandbox"] for kw in launches] == [True, False]
    assert not any("SOME_API_KEY" in kw["env"] for kw in launches)


@pytest.mark.browser
@needs_browser
async def test_only_public_addresses_and_named_hosts_are_reached(site: str, pool: PagePool) -> None:
    closed = site.replace("127.0.0.1", "127.0.0.2")
    for url in (f"{closed}/plain", f"{site}/away?to={closed}/plain", "file:///etc/passwd"):
        async with pool.page(url) as page:
            with pytest.raises(UnreachableError):
                await page.open(url)
    assert [path.partition("?")[0] for path, _ in Handler.asked] == ["/away"]


@pytest.mark.browser
@needs_browser
async def test_the_page_stays_on_its_site_unless_told(site: str) -> None:
    pool = PagePool(parallel=1, user_agent="TestBot/1.0", private_hosts=["127.0.0.1", "127.0.0.2"])
    other = site.replace("127.0.0.1", "127.0.0.2")
    try:
        async with pool.page(site) as page:
            await page.open(f"{site}/leaves")
            assert "Life at Acme" not in (await page.frames())[0].html
        assert [path for path, _ in Handler.asked] == ["/leaves"]
        offered: list[str] = []

        def may_open(url: str) -> bool:
            offered.append(url)
            return True

        async with pool.page(site, may_open=may_open) as page:
            await page.open(f"{site}/leaves")
        assert offered == [f"{other}/plain"]
    finally:
        await pool.aclose()


def test_importing_it_loads_no_browser() -> None:
    code = "import sys, lynxlib.listing.rendered; sys.exit('playwright' in sys.modules)"
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60)
