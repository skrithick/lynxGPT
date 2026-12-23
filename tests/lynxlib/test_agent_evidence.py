from __future__ import annotations

import json
from typing import Any

from test_agent_findings import LISTING

from lynxlib.agent.evidence import (
    api_from_entry,
    best_api_entry,
    pagination_from_link,
    titles_of,
)
from lynxlib.agent.network import NetEntry, NetworkLog, find_arrays, rank_candidates
from lynxlib.agent.settings import AgentSettings


def entry(i: int, body: Any, url: str = "http://h/api", post: Any = None) -> NetEntry:
    method = "GET" if post is None else "POST"
    e = NetEntry(i, url, method, 200, "fetch", "application/json", json=body)
    e.post_data = json.dumps(post) if post is not None else None
    return e


ROWS = {
    "data": {
        "positions": [
            {"id": i, "name": f"Engineer {i}", "positionUrl": f"/p/{i}", "tags": ["a"]}
            for i in range(10)
        ]
    }
}
MENU = {"links": [{"label": "Home"}]}


def test_ranking_and_the_two_texts() -> None:
    assert [p for p, _ in find_arrays(ROWS)] == ["data.positions"]
    entries = [entry(0, MENU), entry(1, ROWS, "http://h/a?page=1&limit=5", post={"q": "b" * 900})]
    entries.append(NetEntry(2, "http://h/page", "GET", 200, "document", ""))
    assert [c.index for c in rank_candidates(entries, LISTING)] == [1]
    log = NetworkLog(LISTING, AgentSettings(_env_file=None))
    assert "no JSON array of listings" in log.list_text()
    log.entries = entries
    assert "#1 POST" in log.list_text()
    assert "http://h/page" in log.list_text()
    shown = log.inspect_text(1)
    assert "array path: data.positions" in shown
    assert "page=1 limit=5" in shown
    assert "b" * 500 not in shown
    assert log.inspect_text(9).startswith("error")
    small = AgentSettings(_env_file=None, crawl_network_inspect_cap=50)
    log = NetworkLog(LISTING, small)
    log.entries = entries
    assert len(log.inspect_text(1)) == 50


def test_api_findings_from_a_get_and_a_post() -> None:
    rows = entry(2, ROWS, "https://a.com/api/search?q=x&start=0")
    got = api_from_entry(rows, LISTING)
    assert got is not None
    assert got["api_items_path"] == "data.positions"
    assert (got["api_title_key"], got["api_url_key"], got["api_tags_key"]) == (
        "name",
        "positionUrl",
        "tags",
    )
    assert "api_location_key" not in got
    assert (got["pagination_kind"], got["pagination_param"], got["page_size"]) == (
        "offset_param",
        "start",
        10,
    )
    body = {"limit": 20, "offset": 0}
    post = api_from_entry(entry(0, ROWS, post=body), LISTING)
    assert post is not None
    assert (post["api_method"], post["pagination_in_body"], post["page_size"]) == ("POST", True, 20)
    whole = api_from_entry(entry(0, ROWS), LISTING)
    assert whole is not None
    assert whole["pagination_kind"] == "none"

    menu = entry(1, MENU)
    assert api_from_entry(menu, LISTING) is None
    assert best_api_entry([menu, rows], LISTING) is rows
    assert best_api_entry([menu, rows], LISTING, "https://a.com/api/search") is rows
    assert "engineer 3" in titles_of(rows, LISTING)


def test_pagination_from_the_next_link() -> None:
    url = "https://x.com/list?q=a"
    page = pagination_from_link({"params": ["page=2"], "selector": "a"}, url)
    assert (page["pagination_kind"], page["pagination_param"]) == ("page_param", "page")
    offset = pagination_from_link({"params": ["from=10"], "selector": "a"}, url)
    assert (offset["pagination_kind"], offset["page_size"]) == ("offset_param", 10)
    link = {"params": [], "selector": "a.next", "href": "https://x.com/p2"}
    assert pagination_from_link(link, url)["pagination_kind"] == "next_link"
    assert pagination_from_link(None, "https://x.com/r?page=1")["pagination_param"] == "page"
    assert pagination_from_link(None, url) == {}
