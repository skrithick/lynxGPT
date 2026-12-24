"""HTML and plain text as lines that keep headings, list items and paragraphs."""

from __future__ import annotations

import pytest

from lynxlib.documents import to_blocks


def test_headings_items_and_paragraphs_are_kept() -> None:
    html = "<h2>Fees</h2><p>Pay <b>online</b></p><ul><li><p>Card</p></li><li>Bank</li></ul>end"
    assert to_blocks(html) == "## Fees\nPay online\n- Card\n- Bank\nend"


def test_escaped_html_and_plain_bullets_are_read() -> None:
    assert to_blocks("&lt;p&gt;A &amp;amp; B&lt;/p&gt;&lt;p&gt;C&lt;/p&gt;") == "A & B\nC"
    assert to_blocks("Bring:\n• one\n\n* two") == "Bring:\n- one\n- two"


def test_scripts_and_repeated_lines_are_left_out() -> None:
    assert to_blocks("<p>a</p><script>x()</script><style>p{}</style><p>a</p><p>b</p>") == "a\nb"


def test_what_postgres_cannot_store_is_removed() -> None:
    assert to_blocks("a\0b \ud800\u200bc") == "ab \ufffdc"


@pytest.mark.parametrize("empty", [None, "", "  \n ", "<p>&nbsp;</p>", 5])
def test_nothing_gives_none(empty: object) -> None:
    assert to_blocks(empty) is None


def test_each_line_is_scrubbed_and_an_emptied_one_goes() -> None:
    def scrub(line: str) -> str:
        return line.replace("secret", "")

    assert to_blocks("<p>one secret</p><li>secret</li><p>two</p>", scrub=scrub) == "one\n- two"


def test_the_length_can_be_limited() -> None:
    assert to_blocks("one\ntwo\nthree", max_chars=8) == "one\ntwo"
    assert to_blocks("x" * 50_000) == "x" * 50_000


def test_deeply_nested_html_does_not_crash() -> None:
    assert to_blocks("<div>" * 200 + "x" + "</div>" * 200) == "x"
    to_blocks("<div>" * 5000 + "x" + "</div>" * 5000)  # the parser itself gives up on this one


def test_a_page_without_a_body_does_not_crash() -> None:
    page = "<!DOCTYPE html><html><head><title>t</title></head><frameset></frameset></html>"
    assert to_blocks(page + "<br>") in (None, "t")
