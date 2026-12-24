"""The JSON inside a page, and finding things in JSON of any shape."""

from __future__ import annotations

import json
from html import escape
from typing import Any

import pytest

from lynxlib.documents.dom import parse_dom
from lynxlib.documents.embedded import (
    embedded_json,
    is_link,
    is_scalar,
    is_title,
    leaves,
    loads,
    norm_key,
    pick,
    schema_nodes,
    value_at,
    walk,
)

DATA = {"items": [{"id": n, "title": f'It\'s "item" {n}'} for n in range(3)]}


def found(html: str) -> list[Any]:
    return embedded_json(parse_dom(html), html)


@pytest.mark.parametrize(
    "html",
    [
        f'<script type="application/json">{json.dumps(DATA)}</script>',
        f"<script>window.__DATA__ = {json.dumps(DATA)};</script>",
        f"<script>var x = JSON.parse({json.dumps(json.dumps(DATA))});</script>",
        "<script>self.__next_f.push([1,"
        + json.dumps(f'1:"$x"\n2a:["$","p",null,{json.dumps(DATA)}]\n')
        + "])</script>",
        f'<div data-props="{escape(json.dumps(DATA | {"pad": "x" * 200}))}"></div>',
    ],
)
def test_json_in_scripts_and_attributes(html: str) -> None:
    [value] = found(html)
    if isinstance(value, list):
        value = value[3]
    assert value["items"] == DATA["items"]


def test_a_single_quoted_literal() -> None:
    html = (
        r"""<script>load(JSON.parse('{"a": "it\'s \x41 long enough to be looked at"}'))</script>"""
    )
    assert found(html) == [{"a": "it's A long enough to be looked at"}]


def test_what_is_no_json_is_left_out() -> None:
    assert found("<script type='application/json'>" + "[" * 100_000 + "</script>") == []
    assert found(f'<script type="application/ld+json">{json.dumps(DATA)}</script>') == []
    assert loads("[" * 100_000) is None
    assert loads("{") is None


def test_schema_nodes() -> None:
    data = {"@graph": [{"@type": ["Event"], "name": "A\nB"}, {"@type": "Person"}]}
    text = json.dumps(data).replace("\\n", "\n")  # a raw line break inside a string
    doc = parse_dom(
        f'<script type="application/ld+json">{text}</script>'
        '<script type="application/ld+json">{broken</script>'
    )
    assert [node["name"] for node in schema_nodes(doc, "Event")] == ["A\nB"]


def test_walk_pick_and_value_at() -> None:
    data = {"a": [{"b": 1}, {"b": 2}, 3]}
    assert (("a", "*", "b"), 2) in list(walk(data))
    assert pick(data, ("a", "*", "b")) == [1, 2]
    assert pick(data, ("x", "*")) == []
    assert value_at({"a": {"b": 1}}, ("a", "b")) == 1
    assert value_at({"a": [1]}, ("a", "b")) is None


def test_leaves_open_objects_three_deep() -> None:
    item = {"a": {"b": {"c": {"d": 1}, "e": 2}}, "Main_Office": {"city": "Pune"}}
    assert leaves(item) == {("a", "b", "e"): 2, ("Main_Office", "city"): "Pune"}
    assert leaves(item, {"mainoffice"})[("Main_Office",)] == {"city": "Pune"}
    assert norm_key("Main_Office") == "mainoffice"


def test_what_a_value_can_be() -> None:
    assert is_link("/a/b")
    assert not is_link("/a b")
    assert not is_link(None)
    assert is_scalar(0)
    assert not is_scalar(True)
    assert not is_scalar(" ")
    assert is_title("Pottery &amp; more")
    assert not any(is_title(v) for v in ("12", "x", "https://a.com", "$1a", "/path", 5, "ab " * 99))
