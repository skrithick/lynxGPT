"""The agent's guarded browser and the preflight check, against loopback sites."""

from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from agent_site import AgentSite, serve
from script_site import descendants, wait_gone
from test_scripts_browser import missing_browser

from lynxlib.agent.page import check_selectors, find_cards, view
from lynxlib.agent.session import BrowserSession, Fetched, preflight
from lynxlib.agent.settings import AgentSettings
from lynxlib.agent.task import ScrapeTask
from lynxlib.fetch import FetchError

_MISSING = missing_browser()
pytestmark = [pytest.mark.browser, pytest.mark.skipif(bool(_MISSING), reason=str(_MISSING))]

TASK = ScrapeTask("listing", "listings", (), ("title",), ("url",))
SETTINGS = AgentSettings(sdk_private_hosts=["127.0.0.1", "localhost"], crawl_fill_wait_s=3)
# `localhost` is not private here, so it stands for an address the settings do not open
STRICT = AgentSettings(sdk_private_hosts=["127.0.0.1"])


@pytest.fixture(scope="module")
def site() -> Iterator[AgentSite]:
    with serve() as running:
        yield running


async def test_a_fit_page_gives_an_open_session_without_the_parent_s_secrets(
    site: AgentSite, monkeypatch: pytest.MonkeyPatch
) -> None:
    from playwright.async_api import BrowserType

    seen: list[dict[str, Any]] = []
    real = BrowserType.launch_persistent_context

    async def launch(self: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs)
        return await real(self, *args, **kwargs)

    monkeypatch.setattr(BrowserType, "launch_persistent_context", launch)
    monkeypatch.setenv("SOME_API_KEY", "secret")
    result, session = await preflight(f"{site.url}/api/", TASK, SETTINGS)
    assert session is not None
    async with session:
        assert (result.ok, result.mode, result.escalated) == (True, "headless", False)
        assert (result.status, result.block_reason) == (200, None)
        assert "SOME_API_KEY" not in seen[0]["env"]
        assert session.allowed_hosts == ["127.0.0.1"]
        await session.page.wait_for_selector(".listing")
        await session.log.settle()
        assert "/api/listings" in session.log.list_text()
        answer = await session.fetch(f"{site.url}/redirect?u=/api/listings?offset=20")
        assert answer.status == 200
        assert '"total": 23' in answer.text
    await session.close()


async def test_an_embedded_board_s_host_joins_and_its_page_is_read(site: AgentSite) -> None:
    result, session = await preflight(f"{site.url}/frame/", TASK, SETTINGS)
    assert session is not None, result
    async with session:
        assert result.ats_hosts == ["localhost"]
        assert session.allowed_hosts == ["127.0.0.1", "localhost"]
        cards = await find_cards(session.page)
        assert (cards[0].selector, cards[0].count) == ("li.listing", 10)
        assert cards[0].frame_url == f"http://localhost:{site.port}/board/"
        report = await check_selectors(
            session.page, "li.listing", {"title": "a", "url": "a"}, frame="/board/"
        )
        assert [f.matched for f in report.fields] == [10, 10]
        seen = await view(session.page, 4000)
        button = next(e for e in seen.elements if e.label == "Apply filters")
        assert button.frame_url
        assert f'[{button.number}] button "Apply filters"' in seen.text
        await button.handle.click()


@pytest.mark.parametrize(
    ("path", "reason"), [("/login/", "login_required"), ("/captcha/", "captcha")]
)
async def test_a_page_unfit_to_explore(site: AgentSite, path: str, reason: str) -> None:
    result, session = await preflight(site.url + path, TASK, SETTINGS)
    assert (session, result.ok, result.block_reason) == (None, False, reason)


async def test_late_filling_is_waited_for_and_a_block_goes_headed(site: AgentSite) -> None:
    result, session = await preflight(f"{site.url}/jsfill/", TASK, SETTINGS)
    assert session is not None, result
    await session.close()
    assert result.waited_for_fill
    assert not result.escalated
    if sys.platform == "linux" and not os.environ.get("DISPLAY"):
        pytest.skip("headed mode here needs Xvfb")
    result, session = await preflight(f"{site.url}/blocked/", TASK, SETTINGS)
    assert session is not None, result
    await session.close()
    assert (result.ok, result.mode, result.escalated) == (True, "headed", True)


async def test_no_way_to_an_address_that_is_not_opened(site: AgentSite) -> None:
    with serve() as canary:
        target = f"http://localhost:{canary.port}/internal"
        result, session = await preflight(target, TASK, STRICT)
        assert (session, result.block_reason) == (None, "unreachable")
        for start in ("redirect", "attack"):
            async with BrowserSession.launch("headless", TASK, STRICT, ["127.0.0.1"]) as session:
                url = f"{site.url}/{start}?u={quote(target)}"
                result_text = ""
                try:
                    await session.page.goto(url)
                    await session.page.wait_for_timeout(1000)
                    result_text = (await view(session.page, 4000)).text
                except Exception as e:
                    result_text = str(e)
                assert "not found" not in result_text
        # off the allowed hosts: refused before anything is sent, redirects included
        async with BrowserSession.launch("headless", TASK, STRICT, ["127.0.0.1"]) as session:
            for url in (target, f"{site.url}/redirect?u={quote(target)}", "file:///etc/passwd"):
                with pytest.raises(FetchError, match="domain not allowed"):
                    await session.fetch(url)
            # allowed by name, and still not a public address
            session.allowed_hosts.append("localhost")
            assert await session.fetch(target) == Fetched(502, "")  # the proxy's refusal
        assert canary.requested == []


def _left(folder: Path) -> list[Path]:
    return list(folder.glob("lynx-chrome-*"))


def _browsers() -> list[int]:
    return [p for p, name in descendants(os.getpid()).items() if "chrom" in name.lower()]


async def test_nothing_is_left_after_closing_or_a_cancelled_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    async with BrowserSession.launch("headless", TASK, SETTINGS, ["127.0.0.1"]):
        running = await asyncio.to_thread(_browsers)
        assert running
        assert _left(tmp_path)
    assert wait_gone(running) == []
    assert _left(tmp_path) == []

    for delay in (0.0, 0.3, 0.8):
        launching = asyncio.create_task(
            preflight("http://127.0.0.1:1/", TASK, SETTINGS)
            if delay == 0
            else BrowserSession._open("headless", TASK, SETTINGS, ["127.0.0.1"])
        )
        await asyncio.sleep(delay)
        launching.cancel()
        launching.cancel()
        with contextlib.suppress(asyncio.CancelledError, AttributeError):  # no session to close
            await (await launching).close()  # it was quicker than the delay
        assert wait_gone(await asyncio.to_thread(_browsers)) == []
        assert _left(tmp_path) == []


def test_importing_the_block_loads_no_playwright() -> None:
    code = (
        "import sys, lynxlib.agent, lynxlib.agent.session, lynxlib.agent.page; "
        "assert not any(m.startswith('playwright') for m in sys.modules)"
    )
    subprocess.run([sys.executable, "-c", code], check=True)
