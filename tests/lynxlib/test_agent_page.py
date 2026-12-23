"""Reading cards, the next link and the numbered view off a page."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator

import pytest
from agent_site import AgentSite, serve
from test_scripts_browser import missing_browser

from lynxlib.agent.page import check_selectors, find_cards, find_next_link, unsafe_control, view
from lynxlib.agent.session import BrowserSession
from lynxlib.agent.settings import AgentSettings
from lynxlib.agent.task import ScrapeTask

_MISSING = missing_browser()
pytestmark = [pytest.mark.browser, pytest.mark.skipif(bool(_MISSING), reason=str(_MISSING))]

TASK = ScrapeTask("listing", "listings", (), ("title",), ("url",))
SETTINGS = AgentSettings(sdk_private_hosts=["127.0.0.1"])


@pytest.fixture(scope="module")
def site() -> Iterator[AgentSite]:
    with serve() as running:
        yield running


@pytest.fixture
async def session() -> AsyncIterator[BrowserSession]:
    async with BrowserSession.launch("headless", TASK, SETTINGS, ["127.0.0.1"]) as opened:
        yield opened


async def test_cards_the_next_link_and_the_view(site: AgentSite, session: BrowserSession) -> None:
    page = session.page
    await page.goto(f"{site.url}/cards/")
    cards = await find_cards(page)
    assert (cards[0].selector, cards[0].count, cards[0].frame_url) == ("li.listing", 10, None)
    assert cards[0].samples[0]["href"] == f"{site.url}/cards/items/1"
    link = await find_next_link(page)
    assert link == {
        "selector": 'a[rel~="next"]',
        "href": f"{site.url}/cards/?page=2",
        "params": ["page=2"],
    }
    report = await check_selectors(page, "li.listing", {"url": "a", "place": ".place"})
    assert [f.matched for f in report.fields] == [10, 10]
    assert "cards 'li.listing': 10" in report.to_text()

    seen = await view(page, 4000)
    assert seen.text.startswith(f"title: Listings\nurl: {site.url}/cards/\n")
    assert f'link "Gardener listing 5" -> {site.url}/cards/items/5' in seen.text
    assert "Town 3" in seen.text
    assert "Hidden" not in seen.text
    assert [e.number for e in seen.elements] == list(range(1, len(seen.elements) + 1))


async def test_the_view_of_a_huge_page_keeps_to_its_cap(session: BrowserSession) -> None:
    await session.page.set_content(
        "<p>" + "words and more words " * 250_000 + "</p>"
        + "<a href='https://example.com/x'>a link to somewhere</a>" * 3000
    )  # fmt: skip
    seen = await view(session.page, 4000)
    assert len(seen.text) <= 4000
    assert "words and more words" in seen.text
    assert 0 < len(seen.elements) < 100
    assert all(f"[{e.number}] " in seen.text for e in seen.elements)


async def test_a_search_may_be_sent_and_an_application_may_not(session: BrowserSession) -> None:
    page = session.page
    await page.set_content(
        "<form method='post'><input id='q' name='q'><button id='go'>Search</button></form>"
        "<form method='post'><input type='email'><input id='a' name='a'>"
        "<button id='apply'>Apply</button><button id='find'>Find</button></form>"
    )
    refused = {}
    for name, enter in (("go", False), ("q", True), ("apply", False), ("find", False), ("a", True)):
        handle = await page.query_selector(f"#{name}")
        assert handle
        refused[name] = bool(await unsafe_control(handle, enter=enter))
    assert refused == {"go": False, "q": False, "apply": True, "find": True, "a": True}


async def test_cards_inside_a_form_that_wraps_the_page(session: BrowserSession) -> None:
    cards = "".join(
        f"<li class='row'><a href='/r/{n}'>Listing number {n}</a></li>" for n in (1, 2, 3)
    )
    await session.page.set_content(f"<form><ul>{cards}</ul></form>")
    found = await find_cards(session.page)
    assert (found[0].selector, found[0].count) == ("li.row", 3)
    assert "a" in found[0].outline
