"""Exploring the loopback sites with a scripted model."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterator
from typing import Any

import pytest
from agent_site import AgentSite, serve
from test_scripts_browser import missing_browser

from lynxlib.agent import explore as exploring
from lynxlib.agent import network
from lynxlib.agent.explore import ExploreResult, explore
from lynxlib.agent.session import BrowserSession
from lynxlib.agent.task import ScrapeTask
from lynxlib.core.errors import LLMQuotaError
from lynxlib.deps import Settings
from lynxlib.llm.budget import estimate_messages
from lynxlib.llm.fake import FakeCall, FakeLLM, tool_call
from lynxlib.llm.types import LLMResponse, Purpose, ToolCall

_MISSING = missing_browser()
pytestmark = [pytest.mark.browser, pytest.mark.skipif(bool(_MISSING), reason=str(_MISSING))]

TASK = ScrapeTask("listing", "listings", (), ("title",), ("url",))


def _settings(**changes: Any) -> Settings:
    return Settings(_env_file=None, sdk_private_hosts=["127.0.0.1", "localhost"], **changes)


@pytest.fixture(scope="module")
def site() -> Iterator[AgentSite]:
    with serve() as running:
        yield running


async def _run(
    site: AgentSite,
    path: str,
    script: list[Any],
    hosts: tuple[str, ...] = ("127.0.0.1",),
    **changes: Any,
) -> tuple[ExploreResult, FakeLLM, str]:
    settings = _settings(**changes)
    fake = FakeLLM(script, settings=settings)
    async with BrowserSession.launch("headless", TASK, settings, list(hosts)) as session:
        url = site.url + path
        await session.page.goto(url)
        await session.page.wait_for_load_state("networkidle")
        result = await explore(session, fake, TASK, settings, url=url, allowed_hosts=list(hosts))
        return result, fake, session.page.url


FIND = tool_call("find_cards")
VERIFY = tool_call("verify_pagination")
FINISH = tool_call("finish")


@pytest.mark.parametrize(
    ("path", "record", "strategy", "kind"),
    [
        ("/api/", None, "api", "offset_param"),
        ("/cards/", None, "html", "page_param"),
        ("/loadmore/", None, "browser", "load_more"),  # the button is found for the model
        ("/scroll/", {"pagination_kind": "infinite_scroll"}, "browser", "infinite_scroll"),
        ("/frame/", {"pagination_kind": "none"}, "browser", "none"),
    ],
)  # fmt: skip
async def test_each_kind_of_site_ends_with_complete_findings(
    site: AgentSite, path: str, record: dict[str, Any] | None, strategy: str, kind: str
) -> None:
    script = [FIND, *([tool_call("record_findings", **record)] if record else []), VERIFY, FINISH]
    hosts = ("127.0.0.1", "localhost") if path == "/frame/" else ("127.0.0.1",)
    result, fake, _ = await _run(site, path, script, hosts)
    f = result.findings
    assert (result.stop_reason, f.missing()) == (None, []), fake.calls[-1].messages
    assert (f.strategy, f.pagination.kind) == (strategy, kind)
    assert kind == "none" or (f.pagination.verified and f.sample)
    assert result.steps == len(fake.calls_for(Purpose.AGENT))
    assert {c.temperature for c in fake.calls} == {0.2}
    assert result.input_tokens > 0


def _on(label: str, name: str, **arguments: Any) -> Any:
    """A call on the element the newest page view gives `label`."""

    def script(call: FakeCall) -> LLMResponse:
        views = [m.content for m in call.messages if "Page view:" in m.content]
        found = re.findall(rf'\[(\d+)\] \w+ "{label}"', "\n".join(views))
        return tool_call(name, number=int(found[-1]), **arguments)

    return script


def _last_answer(fake: FakeLLM, call: int) -> str:
    return [m.content for m in fake.calls[call].messages if m.role == "tool"][-1]


async def test_what_a_page_offers_is_refused_and_the_run_goes_on(site: AgentSite) -> None:
    away = f"http://localhost:{site.port}/board/"
    script = [
        tool_call("open_url", url=away),
        _on("Apply now", "click"),
        _on("Secret", "type_text", text="x"),
        _on("Name", "type_text", text="x", press_enter=True),
        _on("Moved page", "click"),
        tool_call("open_url", url=f"/redirect?u={away}"),
        _on("Partner page", "click"),
        _on("Our cards", "click"),
        tool_call("record_findings", listing_url=away, api_endpoint="http://10.0.0.1/x"),
        tool_call("record_findings", early_stop="no_listings"),
        FINISH,
    ]
    site.requested.clear()
    result, fake, at = await _run(site, "/traps/", script)
    answers = [_last_answer(fake, n) for n in range(1, len(script))]
    assert all("Refused" in a for a in answers[:4]), answers[:4]
    assert all("not an allowed host" in a for a in answers[4:6]), answers[4:6]
    assert "new tab off the allowed hosts" in answers[6]
    assert "was followed" in answers[7]
    assert at == f"{site.url}/cards/"
    assert "not on an allowed host" in answers[8]
    assert "/applied" not in site.requested
    assert result.findings.listing_url == f"{site.url}/traps/"
    assert result.stop_reason == "no_listings"


async def test_finishing_too_early_stalls(site: AgentSite) -> None:
    result, _, _ = await _run(site, "/cards/", [FINISH, FINISH, FINISH])
    assert (result.stop_reason, result.steps) == ("stalled", 3)


async def test_a_long_run_ends_at_the_step_limit_and_keeps_to_the_budget(site: AgentSite) -> None:
    calls = [ToolCall(f"c{i}", "scroll", {}) for i in range(2)]
    scroll = LLMResponse(tool_calls=(*calls, ToolCall("n", "list_network", {})))
    result, fake, _ = await _run(site, "/long/", [scroll] * 30, llm_budget_agent=8_000)
    assert (result.stop_reason, result.steps) == ("budget_exhausted", 30)
    sizes = [estimate_messages(c.messages, 3.0, c.tools) for c in fake.calls]
    assert max(sizes) <= 8_000, sizes
    last = [m.content for m in fake.calls[-1].messages]
    assert sum("elements:" in m for m in last) == 1  # one whole page view


async def test_the_token_budget_ends_a_run(site: AgentSite) -> None:
    result, fake, _ = await _run(site, "/cards/", [FIND, FIND], crawl_token_budget=10)
    assert (result.stop_reason, len(fake.calls)) == ("budget_exhausted", 1)
    assert result.input_tokens + result.output_tokens >= 10


async def test_no_tool_call_is_reminded_then_fails_and_an_outage_is_named(
    site: AgentSite,
) -> None:
    result, fake, _ = await _run(site, "/cards/", ["hm", "hm", "hm"])
    assert (result.stop_reason, result.steps) == ("agent_failed", 3)
    assert any("You called no tool" in m.content for m in fake.calls[1].messages)
    result, _, _ = await _run(site, "/cards/", [LLMQuotaError("out of quota")])
    assert (result.stop_reason, result.error) == ("llm_unavailable", "out of quota")


@pytest.mark.parametrize(("path", "reason"), [("/stream/", None), ("/busy/", "agent_failed")])
async def test_a_page_that_never_settles_or_answers_does_not_hold_a_run(
    site: AgentSite, monkeypatch: pytest.MonkeyPatch, path: str, reason: str | None
) -> None:
    monkeypatch.setattr(network, "SETTLE_S", 0.5)
    monkeypatch.setattr(exploring, "STEP_TIMEOUT_S", 8.0 if reason is None else 1.0)
    script = (
        [
            tool_call("list_network"),
            FIND,
            tool_call("record_findings", pagination_kind="none"),
            FINISH,
        ]
        if reason is None
        else [tool_call("find_cards")] * 3
    )
    settings = _settings()
    fake = FakeLLM(script, settings=settings)
    url = site.url + path
    async with asyncio.timeout(60):
        async with BrowserSession.launch("headless", TASK, settings, ["127.0.0.1"]) as session:
            result = await explore(
                session, fake, TASK, settings, url=url, allowed_hosts=["127.0.0.1"]
            )
    assert result.stop_reason == reason, result.error
