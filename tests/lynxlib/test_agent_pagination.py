"""The pagination check's own limits; what it verifies is covered by the exploring tests."""

from __future__ import annotations

import pytest
from agent_site import serve
from test_scripts_browser import missing_browser

from lynxlib.agent.findings import Findings
from lynxlib.agent.pagination import check_pagination, embedded_items
from lynxlib.agent.session import BrowserSession
from lynxlib.agent.settings import AgentSettings
from lynxlib.agent.task import ScrapeTask

_MISSING = missing_browser()
TASK = ScrapeTask("listing", "listings", (), ("title",), ("url",))


def test_records_embedded_in_a_page() -> None:
    f = Findings()
    f.html.embedded = {"marker": "data = ", "items_path": "a.rows"}
    assert embedded_items('<script>data = {"a": {"rows": [1, 2]}};</script>', f) == [1, 2]
    assert embedded_items('data = JSON.parse("{\\"a\\": {\\"rows\\": [3]}}")', f) == []
    assert embedded_items("nothing here", f) == []


@pytest.mark.browser
@pytest.mark.skipif(bool(_MISSING), reason=str(_MISSING))
async def test_the_check_clicks_nothing_unsafe_and_leaves_no_host() -> None:
    settings = AgentSettings(sdk_private_hosts=["127.0.0.1", "localhost"])
    with serve() as site:
        async with BrowserSession.launch("headless", TASK, settings, ["127.0.0.1"]) as session:
            f = Findings(strategy="browser", listing_url=f"{site.url}/traps/")
            f.html.card_selector = "a"
            f.pagination.kind = "load_more"
            f.pagination.load_more_selector = "button"
            check = await check_pagination(session, f, wait_ms=100)
            assert "refused" in check.evidence
            assert "/applied" not in site.requested
            f.listing_url = f"http://localhost:{site.port}/cards/"
            for strategy in ("browser", "html"):
                f.strategy, f.pagination.kind = strategy, "page_param"
                f.pagination.param = "page"
                check = await check_pagination(session, f, wait_ms=100)
                assert (check.verified, check.first_page_count) == (False, None)
            assert "/cards/" not in site.requested
            assert session.context.pages == [session.page]
