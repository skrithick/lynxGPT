"""Reading NITT's own markup."""

from __future__ import annotations

from datetime import datetime

import pytest

from nitt.parse import attachment_links, notice_heading, notice_links

LISTING = """
<h2>Menu</h2><ul><li><a href="/home/menu.html">outside the content</a></li></ul>
<div class="inner-content">
  <h2>July</h2>
  <ul>
    <li><a href="/home/n/1.pdf">one</a></li>
    <li><a href=" https://www.nitt.edu/home/n/2.html ">two</a></li>
    <li><a href="http://example.org/three.pdf">three</a></li>
    <li><a href="/home/n/1.pdf">one again</a></li>
    <li><a href="/home/n/folder/">a folder</a></li>
    <li><a href="mailto:dean@nitt.edu">mail</a></li>
    <li><a href="http://[broken">broken</a></li>
    <li><a href="">empty</a></li>
    <li><a href="relative.html">relative</a></li>
    <li><a href="HTTP://example.org/shout.pdf">capitals</a></li>
  </ul>
  <h3>June</h3><p>Older</p><ul><li><a href="/home/n/4.html">four</a></li></ul>
  <h3>May</h3>
</div>
"""


def test_notice_links_of_a_list() -> None:
    assert notice_links(LISTING) == [
        "https://www.nitt.edu/home/n/1.pdf",
        "https://www.nitt.edu/home/n/2.html",
        "http://example.org/three.pdf",
        "https://www.nitt.edu/relative.html",  # against the site, not the list, as before
        "HTTP://example.org/shout.pdf",
        "https://www.nitt.edu/home/n/4.html",
    ]


def test_attachments_are_every_pdf_link_of_the_whole_page_in_order() -> None:
    page = """
    <nav><a href="/home/menu.PDF">menu</a></nav>
    <div class="inner-content">
      <a href=" /home/a.pdf ">a</a> <a href="b.pdf">b</a> <a href="/home/a.pdf">a again</a>
      <a href="/home/c.pdf?x=1">query</a> <a href="/home/d.html">page</a>
      <a href="https://example.org/e.Pdf">elsewhere</a> <a href="http://[x.pdf">broken</a>
      <a>no address</a>
    </div>
    """
    assert attachment_links(page) == [
        "https://www.nitt.edu/home/menu.PDF",
        "https://www.nitt.edu/home/a.pdf",
        "https://www.nitt.edu/b.pdf",
        "https://www.nitt.edu/home/a.pdf",  # twice, so that the change hash stays the same
        "https://example.org/e.Pdf",
    ]


@pytest.mark.parametrize(
    "html",
    [
        "",
        "plain text",
        "<<<>>><a href=",
        "\x00\ud800<div class='inner-content'><h2>x",
        "<div>" * 20_000 + "<a href='a.pdf'>x</a>",
        "<![if x]><!DOCTYPE <?xml",
    ],
)
def test_odd_html_never_raises(html: str) -> None:
    assert isinstance(notice_links(html), list)
    assert isinstance(attachment_links(html), list)


def test_heading_of_a_notice() -> None:
    issued = datetime(2026, 11, 6)  # noqa: DTZ001
    assert notice_heading("MBA exams", issued) == "Notice, issued 06 November 2026: MBA exams"
    assert notice_heading("Fee details", None) == "Notice: Fee details"
