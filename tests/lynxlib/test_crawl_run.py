"""Real crawls in a child process, against a loopback site."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
import socket
import subprocess
import sys
import threading
from collections import deque
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import scrapy
from fake_openai import FakeOpenAI, completion
from scrapy.http import HtmlResponse, Response
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine

from lynxlib.crawl import CrawlError, CrawlResult, CrawlRules, crawl_site, run
from lynxlib.crawl.spider import RelevanceMiddleware, Seen
from lynxlib.deps import Settings
from lynxlib.llm.fake import FakeLLM
from lynxlib.llm.models import LlmUsage
from lynxlib.llm.types import LLMResponse, Purpose

FILLER = "Ordinary text about the courses, the departments and the people who teach there. " * 2


def page(*links: str, text: str = FILLER, title: str = "Page") -> str:
    anchors = "".join(f'<a href="{link}">read {i}</a> ' for i, link in enumerate(links))
    return f"<html><head><title>{title}</title></head><body><p>{text}</p>{anchors}</body></html>"


class Site:
    def __init__(self) -> None:
        self.pages: dict[str, str] = {
            "/": page(
                "/a.html",
                "/b.html",
                "/doc.pdf",
                "/blocked/x.html",
                "/soft.html",
                "/to-blocked",
                "/secret/s.html",
                "http://[bad",
                "http://elsewhere.invalid/",
                "/plain.pdf",
                title="Home",
            ),
            "/a.html": page("/", title="A"),
            "/b.html": page("/a.html", title="B"),
            "/soft.html": page("/behind.html", text=f"Page Not Found. {FILLER}"),
        }
        self.redirects = {"/to-blocked": "/blocked/y.html"}
        self.robots = "User-agent: *\nDisallow: /secret/\n"
        self.wants_cookie = False  # if so, a page without it sets it and redirects to itself
        self.requested: list[str] = []
        self.agents: set[str] = set()
        self.hanging, self.hung_up = threading.Event(), threading.Event()
        site = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                site.serve(self)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"

    @contextlib.contextmanager
    def serving(self) -> Iterator[Site]:
        thread = threading.Thread(target=self.httpd.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield self
        finally:
            self.httpd.shutdown()
            thread.join()
            self.httpd.server_close()

    def serve(self, h: BaseHTTPRequestHandler) -> None:
        self.requested.append(h.path)
        self.agents.add(h.headers.get("User-Agent", ""))
        if h.path == "/hang.html":
            self.hanging.set()
            h.connection.settimeout(30)
            with contextlib.suppress(ConnectionError):  # a killed process resets it
                h.connection.recv(1)  # returns only once the crawler is gone
            self.hung_up.set()
            return
        cookie_missing = "seen=1" not in h.headers.get("Cookie", "")
        if self.wants_cookie and cookie_missing and h.path != "/robots.txt":
            h.send_response(302)
            h.send_header("Set-Cookie", "seen=1; Path=/")
            h.send_header("Location", h.path)
            h.end_headers()
            return
        if target := self.redirects.get(h.path):
            h.send_response(302)
            h.send_header("Location", target)
            h.end_headers()
            return
        status, kind, body = 200, "text/html; charset=utf-8", self.pages.get(h.path)
        length = None
        if h.path == "/robots.txt":
            kind, body = "text/plain", self.robots
        elif h.path in ("/doc.pdf", "/plain.pdf"):  # claim a gigabyte: reading one would fail
            kind = "application/pdf" if h.path == "/doc.pdf" else "application/octet-stream"
            body, length = "%PDF-1.4", 10**9
        elif body is None:
            status, body = 404, "no"
        data = body.encode()
        h.send_response(status)
        h.send_header("Content-Type", kind)
        h.send_header("Content-Length", str(length or len(data)))
        h.end_headers()
        h.wfile.write(data)

    def rules(self, *starts: str, **over: Any) -> CrawlRules:
        return CrawlRules(
            start_urls=tuple(self.url + s for s in starts or ("/",)),
            allowed_domains=("127.0.0.1",),
            blocked_paths=("/blocked/",),
            **over,
        )

    def paths(self, result: CrawlResult) -> list[str]:
        return [entry["url"].removeprefix(self.url) for entry in result.pages]


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("NO_PROXY", "no_proxy"):  # on Linux an existing lowercase one wins
        monkeypatch.setenv(name, "127.0.0.1")


@pytest.fixture
def site() -> Iterator[Site]:
    with Site().serving() as server:
        yield server


def settings(**over: Any) -> Settings:
    return Settings(_env_file=None, **{"crawl_delay_s": 0, "fetch_user_agent": "lynx-test"} | over)


async def test_second_crawl_adds_only_new_pages(
    site: Site, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "deep" / "sitemap.json"
    two_deep = settings(crawl_max_depth=2)
    site.wants_cookie = True
    first = await crawl_site(site.rules(), two_deep, path)
    assert sorted(site.paths(first)) == [
        "/",
        "/a.html",
        "/b.html",
        "/doc.pdf",
        "/plain.pdf",  # a PDF by its name only
    ]
    assert first.new == 5
    assert json.loads(path.read_text(encoding="utf-8")) == first.pages
    home, pdf = first.pages[0], next(p for p in first.pages if p["url"].endswith("/doc.pdf"))
    assert home == {
        "url": f"{site.url}/",
        "title": "Home",
        "content_type": "html",
        "discovered_from": None,
        "relevance": "low",
        "status_code": 200,
    }
    assert (pdf["title"], pdf["content_type"]) == ("doc", "pdf")
    assert pdf["discovered_from"] == f"{site.url}/"
    asked = set(site.requested)
    assert not asked & {"/blocked/x.html", "/blocked/y.html", "/behind.html", "/secret/s.html"}
    assert {"/to-blocked", "/soft.html", "/robots.txt"} <= asked
    assert site.agents == {"lynx-test"}
    logs = capsys.readouterr().err  # the child's lines are passed on
    assert "Spider opened" in logs
    assert "listening" not in logs  # no telnet console or remote control server

    written = path.stat().st_mtime_ns
    again = await crawl_site(site.rules(), two_deep, path)
    assert (again.new, again.pages) == (0, first.pages)
    assert path.stat().st_mtime_ns == written

    # A page found only through a known one; what it links to is beyond the depth limit.
    site.pages["/a.html"] = page("/c.html")
    site.pages["/c.html"] = page("/too-deep.html", title="C")
    third = await crawl_site(site.rules(), two_deep, path)
    assert third.new == 1
    assert third.pages[:-1] == first.pages
    assert third.pages[-1]["url"] == f"{site.url}/c.html"
    assert "/too-deep.html" not in site.requested


async def test_a_later_link_can_say_what_a_pdf_is(site: Site, tmp_path: Path) -> None:
    site.pages = {
        "/": (
            f"<html><title>Home</title><body>{FILLER}<a href='/b.html'>B</a>"
            "<a href='/files/1.pdf'><img src='/icon.png'></a><a href='/files/1.pdf'>Syllabus</a>"
            "<a href='/files/2.pdf'>Click here</a><a href='/files/3.pdf'>Click here</a>"
        ),
        "/b.html": f"<html><body>{FILLER}<a href='/files/2.pdf'>The syllabus</a></body></html>",
        **{f"/files/{n}.pdf": "a file" for n in (1, 2, 3)},
    }
    rules = site.rules(pdf_allow=("fees",), pdf_allow_link_text=("syllabus",))
    result = await crawl_site(rules, settings(), tmp_path / "sitemap.json")
    assert sorted(site.paths(result)) == ["/", "/b.html", "/files/1.pdf", "/files/2.pdf"]
    assert "/files/3.pdf" not in site.requested


async def test_two_crawls_in_one_process_each_keep_their_limit(site: Site, tmp_path: Path) -> None:
    links = [f"/p{i}.html" for i in range(12)]
    chain = [f"/n{i}.html" for i in range(8)]
    site.pages = {"/": page(*links)} | {link: page() for link in links}
    site.pages |= {one: page(after) for one, after in itertools.pairwise(chain)}
    known = [{"url": site.url + link} for link in links[:2]]
    (tmp_path / "new.json").write_text(json.dumps(known), encoding="utf-8")
    new, total = await asyncio.gather(
        crawl_site(site.rules(), settings(), tmp_path / "new.json", max_new_pages=3),
        crawl_site(
            site.rules(chain[0]),
            settings(crawl_max_depth=0),  # no limit, so only max_pages ends the chain early
            tmp_path / "total.json",
            max_pages=3,
        ),
    )
    assert (new.new, len(new.pages)) == (3, 5)  # known pages do not count
    assert len({p["url"] for p in new.pages}) == 5
    assert 0 < total.new <= 3


async def test_a_crawl_that_fetches_nothing_is_an_error(site: Site, tmp_path: Path) -> None:
    """Three at once: a closed port alone takes seconds of retries."""
    forbidding = Site()  # its robots.txt refuses everything
    forbidding.robots = "User-agent: *\nDisallow: /\n"
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        port = taken.getsockname()[1]
    down = CrawlRules(start_urls=(f"http://127.0.0.1:{port}/",), allowed_domains=("127.0.0.1",))
    saved = json.dumps([{"url": "http://127.0.0.1/kept"}])
    paths = [tmp_path / f"{name}.json" for name in ("down", "robots", "errors")]
    for path in paths:
        path.write_text(saved, encoding="utf-8")
    with forbidding.serving():
        results = await asyncio.gather(
            crawl_site(down, settings(), paths[0]),
            crawl_site(forbidding.rules(), settings(), paths[1]),
            crawl_site(site.rules("/gone.html"), settings(), paths[2]),
            return_exceptions=True,
        )
    errors = [r for r in results if isinstance(r, CrawlError)]
    assert [(e.code, e.http_status) for e in errors] == [("crawl", 502)] * 3
    assert [e.message.removeprefix("Not one page was fetched: ") for e in errors] == [
        "the site could not be reached (DownloadConnectionRefusedError)",
        "robots.txt forbids crawling",
        "the site answered only with errors (HTTP 404)",
    ]
    assert set(forbidding.requested) == {"/robots.txt"}
    assert [path.read_text(encoding="utf-8") for path in paths] == [saved] * 3


async def test_cancelling_kills_the_child(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    children: list[subprocess.Popen[str]] = []
    threads: list[str] = []
    start, talk = run._start, run._talk

    def spy() -> subprocess.Popen[str]:
        children.append(start())
        return children[-1]

    def named(*args: Any) -> Any:
        threads.append(threading.current_thread().name)
        return talk(*args)

    monkeypatch.setattr(run, "_start", spy)
    monkeypatch.setattr(run, "_talk", named)
    site.pages["/"] = page("/hang.html")
    path = tmp_path / "sitemap.json"
    crawl = asyncio.create_task(crawl_site(site.rules(), settings(), path))
    assert await asyncio.to_thread(site.hanging.wait, 30)
    crawl.cancel()
    with pytest.raises(asyncio.CancelledError):
        await crawl
    assert children[0].returncode is not None
    assert threads[0].startswith("lynx-crawl")  # not one of the shared executor's
    # A venv's python may only be a launcher; the closed connection shows the crawler is gone.
    assert await asyncio.to_thread(site.hung_up.wait, 10)
    assert not path.exists()


@pytest.mark.parametrize(
    ("code", "message"),
    [
        (
            "import sys; print('LYNX noise', flush=True);"
            "sys.exit('ValueError: the-key-123 at http://user:pw@host/')",
            "ValueError: *** at http://***@host/",
        ),
        ("print('{\"new\": 3}')", "the crawler exited with code 0"),
    ],
)
async def test_a_crawler_that_dies_is_an_error(
    code: str, message: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    popen = subprocess.Popen

    def fake(args: list[str], **kw: Any) -> subprocess.Popen[str]:
        return popen([sys.executable, "-c", code], **kw)

    monkeypatch.setattr(run.subprocess, "Popen", fake)
    rules = CrawlRules(start_urls=("http://127.0.0.1/",), allowed_domains=("127.0.0.1",))
    with pytest.raises(CrawlError) as caught:
        await crawl_site(rules, settings(llm_api_keys="the-key-123"), tmp_path / "s.json")
    assert caught.value.message == message


async def test_an_order_that_cannot_be_sent_starts_no_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(self: object) -> str:
        raise ValueError("cannot serialise")

    monkeypatch.setattr(run.CrawlOrder, "model_dump_json", broken)
    monkeypatch.setattr(run, "_start", lambda: pytest.fail("a child was started"))
    rules = CrawlRules(start_urls=("http://127.0.0.1/",), allowed_domains=("127.0.0.1",))
    with pytest.raises(ValueError, match="cannot serialise"):
        await crawl_site(rules, settings(), tmp_path / "s.json")


def test_the_log_is_drained_without_a_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stderr", None)
    lines = iter(["one\n", "two\n"])
    tail: deque[str] = deque()
    run._forward(lines, tail)
    assert list(tail) == ["one", "two"]


async def test_at_high_the_child_asks_the_model_and_saves_the_usage(
    site: Site,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    engine: AsyncEngine,
    db_url: str,
) -> None:
    site.pages = {"/": page()}
    with FakeOpenAI() as fake:
        fake.push(completion("HIGH"))
        for name, value in {
            "DATABASE_URL": str(db_url),
            "LLM_ENABLED": "true",
            "LLM_API_KEYS": "not-a-key",
            "LLM_BASE_URL": fake.base_url,
        }.items():
            monkeypatch.setenv(name, value)
        rules = site.rules(classify_prompt="Label {url}")
        result = await crawl_site(rules, settings(crawl_threshold="high"), tmp_path / "s.json")
    mine = LlmUsage.model == "fake-model"
    async with engine.begin() as conn:
        rows = (await conn.execute(select(LlmUsage.purpose, LlmUsage.ok).where(mine))).all()
        await conn.execute(delete(LlmUsage).where(mine))
    assert result.pages[0]["relevance"] == "high"
    assert fake.bodies()[0]["messages"] == [{"role": "user", "content": f"Label {site.url}/"}]
    assert rows == [(Purpose.REVIEW.value, True)]


# --- labelling, in this process -------------------------------------------------------------------

URL = "http://127.0.0.1/x.html"
RULES = CrawlRules(
    start_urls=(URL,), allowed_domains=("127.0.0.1",), classify_prompt="{url} {title}"
)


async def label(
    llm: FakeLLM, threshold: str = "high", known: tuple[str, ...] = (), body: str = page()
) -> tuple[str, str]:
    middleware = RelevanceMiddleware(RULES, threshold, llm, set(known), Seen())
    request = scrapy.Request(URL)
    response: Response = HtmlResponse(URL, body=body, encoding="utf-8")
    await middleware.process_response(request, response)
    return request.meta["relevance"], request.meta["page_title"]


async def test_the_model_labels_what_the_rules_leave_undecided() -> None:
    llm = FakeLLM(["SKIP"])
    assert await label(llm) == ("skip", "Page")
    (call,) = llm.calls
    assert (call.purpose, call.temperature, call.max_output_tokens) == (Purpose.REVIEW, 0, 512)
    assert call.messages[0].content == f"{URL} Page"


async def test_a_failed_model_call_keeps_the_page() -> None:
    llm = FakeLLM([RuntimeError("quota")])
    assert await label(llm) == ("low", "Page")
    assert len(llm.calls) == 1
    assert await label(FakeLLM(enabled=False)) == ("low", "Page")


@pytest.mark.parametrize(
    ("reply", "expected", "warned"),
    [
        (LLMResponse(finish_reason="length"), "low", True),
        (LLMResponse(text="The page is", finish_reason="length"), "low", True),
        (LLMResponse(text="  "), "low", True),
        (LLMResponse(text="SKIP, since", finish_reason="length"), "skip", False),
        (LLMResponse(text="It is hard to say."), "low", False),
    ],
)
async def test_a_reply_without_a_label_is_a_failed_call(
    reply: LLMResponse, expected: str, warned: bool, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="lynx"):
        assert await label(FakeLLM([reply])) == (expected, "Page")
    events = [r.__dict__["lynx"][1] for r in caplog.records if r.name == "lynx.crawl"]
    assert events == (["crawl.label_failed"] if warned else [])


async def test_the_model_is_not_asked_without_need() -> None:
    llm = FakeLLM()
    assert await label(llm, "low") == ("low", "Page")
    assert await label(llm, known=(URL,)) == ("low", "Page")
    assert await label(llm, body=page(text="short")) == ("skip", "Page")
    assert llm.calls == []


@pytest.mark.parametrize("module", ["lynxlib.crawl", "lynxlib.deps"])
def test_importing_does_not_load_scrapy(module: str) -> None:
    check = f"import sys, {module}; sys.exit(bool({{'scrapy', 'twisted'}} & set(sys.modules)))"
    assert subprocess.run([sys.executable, "-c", check], check=False).returncode == 0


async def test_a_page_that_never_answers_does_not_hold_up_the_crawl(
    site: Site, tmp_path: Path
) -> None:
    site.pages["/"] = page("/hang.html", "/b.html")
    crawl = crawl_site(
        site.rules(), settings(fetch_timeout_s=1), tmp_path / "s.json", max_new_pages=2
    )
    result = await asyncio.wait_for(crawl, 25)  # Scrapy alone waits three minutes
    assert site.paths(result) == ["/", "/b.html"]


async def test_a_site_reached_only_over_ipv6_is_crawled(tmp_path: Path) -> None:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            data = page(title="Six").encode()
            self.send_response(200 if self.path == "/" else 404)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    class Server(ThreadingHTTPServer):
        address_family = socket.AF_INET6

    try:
        server = Server(("::1", 0), Handler)
    except OSError:
        pytest.skip("this machine has no IPv6 loopback")
    thread = threading.Thread(target=server.serve_forever, args=(0.01,))
    thread.start()
    try:
        url = f"http://localhost:{server.server_port}/"
        rules = CrawlRules(start_urls=(url,), allowed_domains=("localhost",))
        result = await crawl_site(rules, settings(), tmp_path / "s.json")
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
    assert [(p["url"], p["title"]) for p in result.pages] == [(url, "Six")]
