from __future__ import annotations

import ast
from typing import Any

import pytest

from lynxlib.agent.findings import Findings, findings_tool, merge_findings
from lynxlib.agent.platforms import known_platform
from lynxlib.agent.render import PROVEN, render
from lynxlib.agent.task import Field, ScrapeTask
from lynxlib.scripts.guard import check_source, read_meta

LISTING = ScrapeTask(
    noun="listing",
    plural="listings",
    fields=(
        Field("location", ("location", "city")),
        Field("tags", ("tags",), many=True),
        Field("description"),
    ),
    title_keys=("title", "name"),
    url_keys=("url", "apply_url", "positionurl"),
    text_field="description",
    schema_type="Thing",
    schema_fields=("description",),
)


def make(strategy: str, kind: str, **over: Any) -> Findings:
    data: dict[str, Any] = {
        "strategy": strategy,
        "listing_url": "https://acme.com/list?x=1",
        "allowed_domains": ["acme.com"],
        "pagination": {
            "kind": kind,
            "param": "page" if kind in ("page_param", "offset_param") else None,
            "next_selector": "a.next" if kind == "next_link" else None,
            "load_more_selector": "button.more" if kind == "load_more" else None,
        },
        "api": {
            "endpoint": "/api/list?per_page=10",
            "items_path": "data.items",
            "title_key": "title",
            "url_key": "href",
            "field_keys": {"location": "loc.name", "bogus": "x"},
        },
        "html": {
            "card_selector": "li.row",
            "title_selector": "a",
            "url_selector": "a",
            "field_selectors": {"location": ".loc", "tags": ".tag"},
        },
        "detail": {"field_selectors": {"description": ".desc"}},
    }
    data.update(over)
    return Findings.model_validate(data)


def cfg_of(source: str) -> dict[str, Any]:
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "CFG":
            value: dict[str, Any] = ast.literal_eval(node.value)
            return value
    raise AssertionError("no CFG")


@pytest.mark.parametrize(("strategy", "kind"), sorted(PROVEN))
def test_every_proven_combination_renders_and_passes_guard(strategy: str, kind: str) -> None:
    for page in (False, True):  # with and without reading each record's own page
        f = make(strategy, kind)
        f.detail.page = page
        src = render(f, LISTING, slug="acme", version=3)
        assert src is not None
        assert check_source(src) == []
        assert read_meta(src)["strategy"] == strategy
        assert "bogus" not in src


def test_unproven_or_incomplete_findings_render_nothing() -> None:
    assert render(make("api", "next_link"), LISTING, slug="a", version=1) is None
    short = make("html", "none", html={"card_selector": "li"})
    assert render(short, LISTING, slug="a", version=1) is None


@pytest.mark.parametrize("strategy", ["api", "html", "browser"])
def test_hostile_values_stay_values(strategy: str) -> None:
    evil = 'a\'b"c\n"); import os # \\ @@CFG@@ @@META@@'
    f = make(strategy, "page_param")
    f.pagination.param = f.html.card_selector = f.api.items_path = evil
    f.api.post_body = {evil: evil}
    src = render(f, LISTING, slug=evil, version=1)
    assert src is not None
    assert check_source(src) == []
    assert read_meta(src)["slug"] == evil
    cfg = cfg_of(src)
    assert cfg["param"] == evil
    assert (cfg["body"] == {evil: evil}) if strategy == "api" else (cfg["card_selector"] == evil)


def test_the_tool_has_the_arguments_of_the_tasks_fields() -> None:
    one = ScrapeTask("row", "rows", (Field("price"),), ("title",), ("url",))
    names = set(findings_tool(one).parameters["properties"])
    assert {n for n in names if "price" in n} == {
        "api_price_key",
        "price_selector",
        "detail_price_selector",
    }
    assert not any("location" in n for n in names)


def test_merge_ignores_what_is_unusable_and_unverifies_on_change() -> None:
    f = make("html", "page_param")
    f.pagination.verified = True
    got = merge_findings(
        f,
        {
            "title_selector": "h2",
            "url_selector": "a.link or similar wait, let us specify the exact selectors " * 3,
            "card_selector": "li[",
            "api_location_key": "city",
            "api_post_body_json": "[1]",
            "displayed_count": "many",
            "price_selector": ".p",
            "notes": None,
        },
        LISTING,
    )
    assert got.changed == ["title_selector", "api_location_key"]
    assert got.ignored == [
        "url_selector",
        "card_selector",
        "api_post_body_json",
        "displayed_count",
        "price_selector",
    ]
    assert f.api.field_keys["location"] == "city"
    assert not f.pagination.verified
    f.pagination.verified = True
    assert merge_findings(f, {"title_selector": "h2"}, LISTING).changed == []
    assert f.pagination.verified
    f.early_stop = "no_listings"
    merge_findings(f, {"card_selector": "li.found"}, LISTING)
    assert f.early_stop is None


PHENOM_HTML = (
    "<script>phApp.ddo = "
    '{"eagerLoadRefineSearch": {"totalHits": 37, "data": {"jobs": []}}};</script>'
)


@pytest.mark.parametrize(
    ("url", "html"),
    [
        ("https://x.wd5.myworkdayjobs.com/en-US/Site?level=a&level=b", None),
        ("https://acme.com/us/en/search-results", PHENOM_HTML),
        ("https://acme.eightfold.ai/careers?level=a&level=b", "<script>pcsxConfig</script>"),
    ],
)
def test_platforms_render_with_only_the_tasks_fields(url: str, html: str | None) -> None:
    bare = ScrapeTask("row", "rows", (), ("title",), ("url",))
    for task in (LISTING, bare):
        f = known_platform(url, html, task)
        assert f is not None
        assert f.missing() == ["pagination_verified (call verify_pagination)"]
        f.pagination.verified = True
        src = render(f, task, slug="x", version=1)
        assert src is not None
        assert check_source(src) == []
        cfg = cfg_of(src)
        if task is bare:
            assert not cfg["fields"]
            assert not cfg.get("detail_url")
            assert not cfg["detail_page"]
        if "eagerLoad" in (html or ""):
            assert f.displayed_count == 37
        else:
            assert cfg["query"].get("level") == ["a", "b"] or cfg["body"]["appliedFacets"]


def test_the_tasks_recipe_comes_first() -> None:
    mine = make("api", "none")
    task = ScrapeTask("row", "rows", (), ("title",), ("url",), recipe=lambda url: mine)
    assert known_platform("https://x.wd5.myworkdayjobs.com/Site", None, task) is mine
    assert known_platform("https://acme.com/list", "<p></p>", LISTING) is None
