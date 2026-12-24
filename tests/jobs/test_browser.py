"""Tier 2 with a real Chromium against a server on this machine."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncIterator, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urlsplit

import pytest
from playwright.async_api import async_playwright

from jobs.browser import BrowserPool
from jobs.http import open_http
from jobs.settings import JobSettings
from lynxlib.fetch import AsyncFetcher, BlockedError
from lynxlib.listing.reader import NoListing

pytestmark = pytest.mark.browser
PRIVATE = ["127.0.0.1"]

LONG = "You will design, build and run the services that our customers use every day. " * 10
TOTAL = 23

# The list and each job's text come from POST requests, as on most single-page sites.
APP = """<html><body><div id="root"></div><script>
const post = (u, b) => fetch(u, {method: 'POST', body: JSON.stringify(b),
  headers: {'content-type': 'application/json', 'x-site': 'acme'}}).then(r => r.json());
const root = document.getElementById('root');
const id = location.pathname.split('/')[2];
if (id) post('/api/job', {jobId: id}).then(j => root.innerHTML = '<h1>' + j.title + '</h1>'
  + '<div>' + j.description + '</div>');
else post('/api/list', {filter: {page: 0, limit: 5}}).then(d => root.innerHTML =
  d.items.map(j => '<li><a href="/job/' + j.jobId + '">' + j.jobTitle + '</a></li>').join(''));
</script></body></html>"""

LOAD_MORE = """<html><body><ul id="list"></ul><button id="more">Load more jobs</button><script>
let n = 0;
const add = () => { for (let i = 0; i < 4 && n < 10; i++, n++) document.getElementById('list')
  .insertAdjacentHTML('beforeend', '<li><a href="/plain/jobs/' + (5000 + n) + '">Welder number '
  + (5000 + n) + '</a><span>Pune, India</span></li>');
  if (n >= 10) document.getElementById('more').remove(); };
document.getElementById('more').onclick = () => setTimeout(add, 150);
add();
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    asked: ClassVar[list[tuple[str, str, str]]] = []  # method, path, body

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
        self.asked.append(("GET", self.path, ""))
        path = urlsplit(self.path).path
        if path == "/app" or path.startswith("/job/"):
            self._send(APP)
        elif path == "/more":
            self._send(LOAD_MORE)
        elif path.startswith("/plain/jobs/"):
            name = path.rpartition("/")[2]
            self._send(f"<main><h1>Welder number {name}</h1><p>{LONG}</p></main>")
        elif path == "/none":
            self._send("<h1>Life at Acme</h1><a href='/none/values'>Our values</a>")
        elif path == "/blocked":
            self._send("no", status=403)
        else:
            self._send("", status=404)

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers["Content-Length"])).decode()
        self.asked.append(("POST", self.path, raw))
        if self.headers.get("x-site") != "acme":
            self._send("{}", "application/json", 400)
            return
        body = json.loads(raw)
        if self.path == "/api/job":
            number = int(body["jobId"])
            reply: dict[str, Any] = {
                "title": f"Nurse number {number}",
                "description": f"<p>{LONG}</p>",
            }
        else:
            start = body["filter"]["page"] * body["filter"]["limit"]
            numbers = range(7000 + start, min(7000 + start + body["filter"]["limit"], 7000 + TOTAL))
            items = [
                {"jobId": n, "jobTitle": f"Nurse number {n}", "location": "Kochi, India"}
                for n in numbers
            ]
            reply = {"totalCount": TOTAL, "items": items}
        self._send(json.dumps(reply), "application/json")


@pytest.fixture(scope="module")
def site() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.fixture(scope="module")
async def pool() -> AsyncIterator[BrowserPool]:
    async with async_playwright() as driver:
        installed = await asyncio.to_thread(Path(driver.chromium.executable_path).exists)
    if not installed:
        pytest.skip("Chromium is not installed")
    found = BrowserPool(JobSettings(), private_hosts=PRIVATE)
    yield found
    await found.aclose()


@pytest.fixture
async def http() -> AsyncIterator[AsyncFetcher]:
    client = open_http(
        JobSettings(jobs_http_retries=0), intervals={"127.0.0.1": 0}, private_hosts=PRIVATE
    )
    Handler.asked.clear()
    yield client
    await client.aclose()


async def test_a_listing_and_its_texts_from_the_pages_own_requests(
    site: str, pool: BrowserPool, http: AsyncFetcher
) -> None:
    listing = await pool.read(f"{site}/app", http, frozenset())
    assert listing.complete
    assert len(listing.records) == TOTAL
    assert all("every day" in r["description"] for r in listing.records)
    assert listing.records[-1]["url"] == f"{site}/job/7022"  # never shown on the page
    # Learned once in the browser, then repeated with the same method and body.
    bodies = [json.loads(b) for m, p, b in Handler.asked if (m, p) == ("POST", "/api/list")]
    assert {"filter": {"page": 0, "limit": 100}} in bodies
    assert sum(p == "/api/job" for _, p, _ in Handler.asked) >= TOTAL


async def test_load_more(site: str, pool: BrowserPool, http: AsyncFetcher) -> None:
    known = frozenset({f"{site}/plain/jobs/5000"})
    listing = await pool.read(f"{site}/more", http, known)
    assert [r["url"][-4:] for r in listing.records] == [str(5000 + n) for n in range(10)]
    assert ["description" in r for r in listing.records] == [False] + [True] * 9


async def test_no_jobs_and_blocks(
    site: str, pool: BrowserPool, http: AsyncFetcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jobs.browser.STILL_S", 1.0)
    with pytest.raises(NoListing):
        await pool.read(f"{site}/none", http, frozenset())
    with pytest.raises(BlockedError):
        await pool.read(f"{site}/blocked", http, frozenset())


async def test_evidence(site: str, pool: BrowserPool) -> None:
    seen = await pool.evidence(f"{site}/app")
    assert "Nurse number 7004" in seen.html
    [reply] = seen.replies
    assert (reply.method, json.loads(reply.body or "")["filter"]["page"]) == ("POST", 0)
