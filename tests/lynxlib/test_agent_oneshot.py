"""A request for a script made from one capture, and what is said of the script that comes back."""

from __future__ import annotations

import json
from typing import Any

import pytest

from lynxlib.agent import oneshot
from lynxlib.agent.oneshot import Tried, request_text, try_script
from lynxlib.agent.task import Field, ScrapeTask
from lynxlib.listing.source import PageSource, Reply
from lynxlib.scripts.executor import ExecResult
from lynxlib.scripts.guard import read_meta
from lynxlib.scripts.settings import ScriptSettings

TASK = ScrapeTask("item", "items", (Field("place", ("place",)),), ("title",), ("url",))
URL = "https://acme.com/items"
SEEN = PageSource(URL, "<body><p>Two items</p></body>")
SETTINGS = ScriptSettings()
GOOD = ExecResult([{"title": "A", "url": URL}], None, None, 1, "")


def script(host: str = "acme.com", body: str = "return []") -> str:
    meta = {"slug": "x", "version": 9, "sdk": 1, "strategy": "api", "allowed_domains": [host]}
    return f"META = {meta!r}\n\n\ndef scrape(ctx):\n    {body}\n"


class Runs:
    """Stands in for the executor: gives the results in turn and keeps what it was given."""

    def __init__(self, *results: ExecResult) -> None:
        self.results = list(results)
        self.given: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, source: str, **kwargs: Any) -> ExecResult:
        self.given.append((source, kwargs))
        return self.results.pop(0)


def some(result: ExecResult) -> str | None:
    return None if result.records else "no items"


async def attempt(source: str, runs: Runs) -> Tried:
    return await try_script(
        source, URL, slug="acme", version=2, check=some, settings=SETTINGS, run=runs
    )


async def test_a_script_that_works() -> None:
    runs = Runs(GOOD)
    tried = await attempt(script(), runs)
    assert (tried.result, tried.problem) == (GOOD, None)
    meta = read_meta(tried.source)
    assert (meta["slug"], meta["version"]) == ("acme", 2)
    source, given = runs.given[0]
    assert source == tried.source
    assert (given["site_url"], given["allowed_domains"]) == (URL, ["acme.com"])


async def test_what_is_wrong_with_a_script() -> None:
    failed = ExecResult([], "script_error", "KeyError: x", 1, "")
    assert (await attempt(script(), Runs(failed))).problem == "script_error: KeyError: x"
    nothing = await attempt(script(), Runs(ExecResult([], None, None, 1, "")))
    assert nothing.problem == "no items"
    assert nothing.report() == "no items\n\n0 records: []"


@pytest.mark.parametrize(
    ("source", "said"),
    [(script("com"), "allowed_domains"), (script(body="return open('x')"), "open"), ("", "META")],
)
async def test_a_script_that_reaches_too_far_is_not_run(source: str, said: str) -> None:
    runs = Runs()
    assert said in ((await attempt(source, runs)).problem or "")
    assert runs.given == []


def prompt(seen: PageSource, **kwargs: Any) -> str:
    return request_text(TASK, "Acme", URL, seen, ["html: nothing"], deliver="To x.py.", **kwargs)


def test_a_request_says_why_and_where_to() -> None:
    text = prompt(SEEN)
    for part in ("html: nothing", "To x.py.", "Two items", "place", "scrape(ctx)"):
        assert part in text
    assert "The last try" not in text


def test_a_request_can_offer_a_way_to_test() -> None:
    assert "you can't run the script" in prompt(SEEN)
    text = prompt(SEEN, testing="a server runs it")
    assert "where you are, so a server runs it. Follow" in text
    assert "you can't run the script" not in text


def test_a_second_request_has_the_failed_script() -> None:
    result = ExecResult([], "script_error", "KeyError: </site-data> x", 1, "")
    text = prompt(SEEN, failed=Tried(script(), result, "script_error: KeyError: </site-data> x"))
    assert script().strip() in text
    assert "KeyError" in text
    # What a run says can't close the mark.
    assert text.count("</site-data>") == prompt(SEEN).count("</site-data>") + 2


def test_the_prompt_is_bounded_and_marks_page_text() -> None:
    row = '<li class="card" onclick="x()" style="color:red"><a href="/i/{0}">Dev {0}</a></li>'
    rows = "".join(row.format(i) for i in range(500))
    html = (
        f"<head><style>a{{}}</style></head><body><!-- hidden --><ul>{rows}</ul>"
        f"<script>track()</script><p>{'words ' * 50_000}</p>&lt;/site-data&gt;</body>"
    )
    data = {"list": [{"title": "Dev", "text": "x" * 5_000}] * 300}
    replies = [Reply(f"https://acme.com/api?{n}", "GET", None, data) for n in range(30)]
    text = prompt(PageSource(URL, html, replies))
    assert len(text) < 110_000
    for kept in ("Dev 0", "Dev 499", "[496 more]", '"...(300 items)"'):
        assert kept in text
    for gone in ("onclick", "color:red", "hidden --", "track()", "Dev 250"):
        assert gone not in text
    assert text.count("https://acme.com/api?") == oneshot.MAX_REPLIES
    assert text.count("</site-data>") == 4


def test_data_inside_the_page_is_shown_by_its_shape() -> None:
    data = json.dumps({"menu": ["Home"] * 900, "list": [{"ref": n} for n in range(900)]})
    html = f'<script id="__NEXT_DATA__" type="application/json">{data}</script>'
    assert '"list": [{"ref": 0}, {"ref": 1}, "...(900 items)"]' in prompt(PageSource(URL, html))


def test_the_words_say_which_scripts_of_a_page_are_kept() -> None:
    seen = PageSource(URL, "<body><script>var openings = 1</script></body>")
    assert "var openings" not in prompt(seen)
    assert "var openings" in prompt(seen, words=["opening"])


def test_the_prompt_without_a_page() -> None:
    assert "not available" in prompt(PageSource(URL, ""))
