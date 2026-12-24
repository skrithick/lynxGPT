"""A page's tree: its visible text and its main content."""

from __future__ import annotations

import re

from lynxlib.documents.dom import (
    in_chrome,
    in_footer,
    is_bot_check,
    main_html,
    naming_attributes,
    outer_html,
    parse_dom,
    visible_strings,
    visible_text,
)

LONG = "You will read, write and build the things that our members use every day. " * 10


def test_visible_text_and_the_element_of_each_piece() -> None:
    doc = parse_dom(
        "<title>No</title><div class='a' id='b'> One\n two <b>three</b> four<script>no</script>"
        "<!-- no --></div>"
    )
    assert [(text, el.tag) for text, el in visible_strings(doc)] == [
        ("One two", "div"),
        ("three", "b"),
        ("four", "div"),
    ]
    assert visible_text(doc) == "One two three four"
    assert naming_attributes(doc.find(".//div")) == "a b"
    assert outer_html(doc.find(".//b")) == "<b>three</b>"


def test_menus_and_footers() -> None:
    doc = parse_dom(
        "<header><i id='top'>x</i><article><i id='card'>x</i></article></header>"
        "<footer><i id='foot'>x</i></footer><nav><main><i id='main'>x</i></main></nav>"
    )
    at = {el.get("id"): el for el in doc.iter("i")}
    assert [name for name, el in at.items() if in_chrome(el)] == ["top", "foot"]
    assert [name for name, el in at.items() if in_footer(el)] == ["foot"]


def test_main_html_keeps_structure_and_drops_the_rest() -> None:
    body = (
        "<header><a href='/'>Acme</a></header><nav>Menu</nav><main><h1>Pottery</h1>"
        f"<h2>About</h2><p>{LONG}</p><ul><li>Clay</li></ul>"
        "<div class='related-items'><a href='/items/9'>Other item</a></div></main>"
        "<footer>Offices: Berlin</footer>"
    )
    text = main_html(parse_dom(body)) or ""
    assert text.startswith("<main><h1>Pottery</h1>")
    assert "<li>Clay</li>" in text
    assert "Menu" not in text
    assert "Other item" not in text
    assert "Berlin" not in text


def test_main_html_of_a_named_area_or_of_nothing() -> None:
    page = f"<main><p>Aside from it</p><div class='item-body'><p>{LONG}</p></div></main>"
    area = re.compile("item-body")
    assert "Aside" not in (main_html(parse_dom(page), text_area=area) or "")
    assert "Aside" in (main_html(parse_dom(page)) or "")
    assert main_html(parse_dom("<main>Loading</main>")) is None
    assert main_html(parse_dom("<main>Loading</main>"), min_chars=5) == "<main>Loading</main>"


def test_bot_checks() -> None:
    assert is_bot_check("<h1>Access Denied</h1>")
    assert not is_bot_check(f"<p>Access denied policies</p><p>{LONG * 3}</p>")


def test_unreadable_pages_are_empty() -> None:
    for html in ("", "<", "\x00", "<?xml encoding='x'?>"):
        assert visible_text(parse_dom(html)) in ("", "<")
        assert main_html(parse_dom(html)) is None
