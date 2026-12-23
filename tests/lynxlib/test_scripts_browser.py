"""The kit's browser, and scripts that use it in a child process."""

from __future__ import annotations

import asyncio
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from script_site import (
    ScriptSite,
    descendants,
    guard_off,
    serve,
    start_parent,
    wait_gone,
    write_script,
)

from lynxlib.scripts import BlockedError, Context, FetchError, UnreachableError
from lynxlib.scripts.executor import ExecResult, run_script
from lynxlib.scripts.settings import ScriptSettings


def missing_browser() -> str | None:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return "Playwright is not installed (uv sync --extra browser)"
    with sync_playwright() as playwright:
        if Path(playwright.chromium.executable_path).exists():
            return None
    return "Playwright has no Chromium (uv run playwright install chromium)"


_MISSING = missing_browser()
pytestmark = [pytest.mark.browser, pytest.mark.skipif(bool(_MISSING), reason=str(_MISSING))]
SETTINGS = ScriptSettings(sdk_request_delay_s=0, sdk_retries=0, sdk_timeout_s=5)


@pytest.fixture(scope="module")
def site() -> Iterator[ScriptSite]:
    with serve() as running:
        yield running


# Not shared: an open sync Playwright blocks the event loop the async tests need.
@pytest.fixture
def ctx(site: ScriptSite) -> Iterator[Context]:
    with Context(site.url, ["127.0.0.1"], "headless", SETTINGS) as context:
        yield context


def test_load_more_until_gone(ctx: Context, site: ScriptSite) -> None:
    ctx.goto(f"{site.url}/loadmore/")
    assert ctx.wait_for_items("li.card")
    assert ctx.click_until_gone("#more", pause_s=0.2) == 2
    assert len(ctx.soup(ctx.html()).select("li.card")) == 23
    assert ctx.abs_url("items/1") == f"{site.url}/loadmore/items/1"


def test_scroll_until_stable_and_waiting(ctx: Context, site: ScriptSite) -> None:
    ctx.goto(f"{site.url}/scroll/")
    assert ctx.scroll_until_stable(pause_s=0.3, item_selector="li.card") >= 3
    assert len(ctx.soup(ctx.html()).select("li.card")) == 24
    assert ctx.wait_for_text(chars=20)
    assert not ctx.wait_for_text(chars=100_000, timeout_s=0.2)
    assert not ctx.wait_for_items(".nothing", timeout_s=0.2)


def test_frame_html(ctx: Context, site: ScriptSite) -> None:
    ctx.goto(f"{site.url}/frames/")
    board = ctx.soup(ctx.html(frame_url_contains="/frames/board"))
    assert len(board.select(".opening")) == 8
    with pytest.raises(FetchError, match="no frame"):
        ctx.html(frame_url_contains="/nope")


def test_navigation_keeps_to_the_allowed_domains(ctx: Context, site: ScriptSite) -> None:
    with pytest.raises(FetchError, match="domain not allowed"):
        ctx.goto("http://evil.example/")
    with pytest.raises(FetchError, match="domain not allowed"):
        ctx.goto("file:///etc/passwd")
    ctx.goto(f"{site.url}/frames/")
    ctx.page.evaluate("setTimeout(() => { location.href = 'http://evil.example/' }, 0)")
    time.sleep(0.5)
    assert ctx.page.url.startswith(site.url)


def test_refusal_and_unreachable_navigation(ctx: Context, site: ScriptSite) -> None:
    with pytest.raises(BlockedError):
        ctx.goto(f"{site.url}/blocked/")
    with pytest.raises(UnreachableError):
        ctx.goto("http://127.0.0.1:1/")


BROWSE = """
def scrape(ctx):
    ctx.goto(ctx.site_url)
    ctx.click_until_gone("#more", pause_s=0.2)
    soup = ctx.soup(ctx.html())
    return [
        {"title": ctx.clean(a.get_text()), "url": ctx.abs_url(a.get("href"))}
        for a in soup.select("li.card a")
    ]
"""


async def run(folder: Path, body: str, url: str, mode: str = "headless") -> ExecResult:
    return await run_script(
        write_script(folder, body),
        site_url=url,
        allowed_domains=["127.0.0.1"],
        mode=mode,
        settings=SETTINGS,
        timeout_s=90,
    )


async def test_a_browser_script(tmp_path: Path, site: ScriptSite) -> None:
    result = await run(tmp_path, BROWSE, f"{site.url}/loadmore/")
    assert result.error_kind is None, result.stderr_tail
    assert len(result.records) == 23


async def test_headless_is_refused_where_headed_passes(tmp_path: Path, site: ScriptSite) -> None:
    refused = await run(tmp_path, BROWSE, f"{site.url}/blocked/")
    assert refused.error_kind == "blocked"
    if sys.platform == "linux" and not shutil.which("xvfb-run"):
        pytest.skip("headed mode here needs xvfb-run")
    headed = await run(tmp_path, BROWSE, f"{site.url}/blocked/", "headed")
    assert headed.error_kind is None, headed.stderr_tail
    assert len(headed.records) == 6


async def test_an_unreachable_page_in_a_browser_script(tmp_path: Path) -> None:
    body = "def scrape(ctx):\n    ctx.page.goto('http://127.0.0.1:1/')\n    return []\n"
    result = await run(tmp_path, body, "http://127.0.0.1/")
    assert result.error_kind == "unreachable"


async def test_stopping_a_script_takes_its_browser_with_it(
    tmp_path: Path, site: ScriptSite, monkeypatch: pytest.MonkeyPatch
) -> None:
    children: list[int] = []
    folders: list[Path] = []
    real = subprocess.Popen

    class Recorded(real):  # type: ignore[type-arg,valid-type,misc]
        def __init__(self, args: Any, **kwargs: Any) -> None:
            super().__init__(args, **kwargs)
            if "lynxlib.scripts.child" in args:
                children.append(self.pid)
                folders.append(Path(kwargs["cwd"]))

    monkeypatch.setattr(subprocess, "Popen", Recorded)
    body = (
        "def scrape(ctx):\n    ctx.goto(ctx.site_url)\n    ctx.http.get(ctx.site_url + '?up')\n"
        "    while True:\n        pass\n"
    )
    site.requested.clear()
    task = asyncio.create_task(run(tmp_path, body, f"{site.url}/frames/"))
    async with asyncio.timeout(60):
        while site.requested.count("/frames/") < 2:
            assert not task.done(), task.result()
            await asyncio.sleep(0.1)
    tree = await asyncio.to_thread(descendants, children[0])
    assert any("chrom" in name.lower() for name in tree.values()), tree
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert wait_gone([children[0], *tree]) == []
    assert not folders[0].exists()  # the browser's profile with it


# The browser barriers without the guard: what a script that got past it would meet.


@pytest.fixture
def unguarded(monkeypatch: pytest.MonkeyPatch) -> None:
    guard_off(monkeypatch)


async def test_the_browser_reads_no_file_in_any_page(
    tmp_path: Path, site: ScriptSite, unguarded: None
) -> None:
    fake = tmp_path / "fake.txt"
    fake.write_text("FAKE-CONTENT", encoding="utf-8")
    body = f"""
def scrape(ctx):
    ctx.goto(ctx.site_url)
    found = []
    for url in [{fake.as_uri()!r}, "view-source:" + {fake.as_uri()!r}]:
        for page in [ctx.page, ctx.page.context.new_page()]:
            try:
                page.goto(url)
                found.append({{"title": page.content()}})
            except Exception as e:
                found.append({{"title": "refused"}})
    other = ctx.page.context.new_page()
    try:
        other.goto("http://evil.example/")
    except Exception as e:
        found.append({{"title": str(e)}})
    return found
"""
    result = await run(tmp_path, body, f"{site.url}/frames/")
    assert result.error_kind is None, result.error
    assert [r["title"] for r in result.records[:4]] == ["refused"] * 4
    assert "ERR_BLOCKED_BY_CLIENT" in result.records[4]["title"]


FULFILL = "ctx.page.route('**/*', lambda r: r.fulfill(path=FILE))\n    ctx.goto(ctx.site_url)"
SCREENSHOT = "ctx.goto(ctx.site_url)\n    ctx.page.screenshot(path=FILE)"


@pytest.mark.parametrize("statement", [FULFILL, SCREENSHOT], ids=["read", "write"])
async def test_playwright_reading_or_writing_a_file_for_a_script_is_refused(
    tmp_path: Path, site: ScriptSite, unguarded: None, statement: str
) -> None:
    fake = tmp_path / "fake.png"
    fake.write_text("FAKE-CONTENT", encoding="utf-8")
    body = f"def scrape(ctx):\n    {statement.replace('FILE', repr(str(fake)))}\n    return []\n"
    result = await run(tmp_path, body, f"{site.url}/frames/")
    assert result.error_kind == "guard_violation", result
    assert "refused at run time" in (result.error or "")
    assert fake.read_text(encoding="utf-8") == "FAKE-CONTENT"


def test_a_killed_parent_takes_the_browser_with_it(tmp_path: Path, site: ScriptSite) -> None:
    body = (
        "def scrape(ctx):\n    ctx.goto(ctx.site_url)\n    ctx.http.get(ctx.site_url)\n"
        "    while True:\n        pass\n"
    )
    path = write_script(tmp_path, body)
    site.requested.clear()
    parent = start_parent(path, f"{site.url}/frames/")
    try:
        assert parent.stdout
        pid = int(parent.stdout.readline())
        deadline = time.monotonic() + 60
        while site.requested.count("/frames/") < 2:
            assert parent.poll() is None
            assert time.monotonic() < deadline
            time.sleep(0.1)
        tree = descendants(pid)
        assert any("chrom" in name.lower() for name in tree.values()), tree
        os.kill(pid, signal.SIGTERM)
        assert wait_gone(list(tree)) == []
    finally:
        parent.kill()
        parent.wait()
        parent.stdout.close()
