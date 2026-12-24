"""Our side of running a scraper script: the settings it gets, and how its result is judged."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from jobs.executor import ScriptError, read_result, run_script, script_settings
from jobs.listing import Listing
from jobs.settings import JobSettings
from lynxlib.scripts.executor import ExecResult

HEAD = (
    'META = {"slug": "t", "version": 1, "sdk": 1, "strategy": "html", '
    '"allowed_domains": ["127.0.0.1"]}\n\n'
)
SCRIPT = """
def scrape(ctx):
    soup = ctx.soup(ctx.http.get(ctx.site_url + "/list").text)
    jobs = [
        {"title": a.get_text(), "url": ctx.abs_url(a["href"]), "ats_id": a["href"][5:]}
        for a in soup.select("a")
    ]

    def detail(job):
        html = ctx.http.get(job["url"]).text
        return {
            "description": ctx.page_description(
                html, schema_type="JobPosting", fields=["description"], as_html=True
            )
        }

    return ctx.fetch_details(jobs, detail)
"""


class Site(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        links = "".join(f'<a href="/job/{i}">Engineer {i}</a>' for i in range(1, 4))
        body = links if self.path == "/list" else f"<main><p>Job {self.path[5:]}</p></main>"
        self.send_response(404 if self.path.startswith("/gone") else 200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, format: str, *args: Any) -> None: ...


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setenv("SDK_PRIVATE_HOSTS", "127.0.0.1")
    with ThreadingHTTPServer(("127.0.0.1", 0), Site) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{server.server_port}"
        server.shutdown()


async def run(body: str, url: str, known: set[str] | None = None) -> Listing:
    settings = JobSettings(jobs_http_retries=0, jobs_http_timeout_s=10, jobs_board_timeout_s=60)
    return await run_script(HEAD + body, url, settings, known=known or set())


async def test_a_script_reads_all_but_known_jobs(site: str) -> None:
    listing = await run(SCRIPT, site, {"2"})
    assert [r["url"] for r in listing.records] == [f"{site}/job/{i}" for i in (1, 2, 3)]
    assert listing.records[0]["description"] == "<p>Job 1</p>"
    assert "description" not in listing.records[1]
    assert listing.complete


async def test_a_script_that_reads_no_job_page_fails(site: str) -> None:
    with pytest.raises(ScriptError, match="all 3 job pages failed") as error:
        await run(SCRIPT.replace('job["url"]', 'ctx.site_url + "/gone"'), site)
    assert "HTTP 404" in error.value.message


async def test_a_refused_script_says_why() -> None:
    with pytest.raises(ScriptError, match="os") as error:
        await run("import os\n\ndef scrape(ctx):\n    return []\n", "http://127.0.0.1/")
    assert (error.value.kind, error.value.code) == ("guard_violation", "guard_violation")


def test_how_a_result_is_judged() -> None:
    jobs = [{"title": "A"}]
    assert read_result(ExecResult(jobs, None, None, 1, "", False, 3, 2)) == Listing(jobs, False)
    assert read_result(ExecResult(jobs, None, None, 1, "", True, 2, 2)) == Listing(jobs)
    with pytest.raises(ScriptError, match="no entry") as error:
        read_result(ExecResult([], "blocked", "no entry", 1, ""))
    assert error.value.kind == "blocked"


def test_our_settings_reach_the_scripts() -> None:
    ours = JobSettings(
        jobs_user_agent="agent/1",
        jobs_http_retries=1,
        jobs_http_timeout_s=7,
        jobs_board_timeout_s=9,
    )
    s = script_settings(ours)
    assert (s.sdk_user_agent, s.sdk_retries, s.sdk_timeout_s) == ("agent/1", 1, 7)
    assert (s.crawl_nav_timeout_s, s.scrape_timeout_s) == (7, 9)
    assert (s.sdk_request_delay_s, s.sdk_per_host) == (0.25, 4)
