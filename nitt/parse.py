"""Links of the notice lists and of a notice, and a notice's heading. Nothing here raises on
odd HTML.

Which links are taken decides the change hash of a notice, so it must stay as it is.
"""

from __future__ import annotations

from datetime import datetime

from bs4 import BeautifulSoup

from lynxlib.documents.text import storable
from lynxlib.fetch import absolute_url
from nitt.rules import CONTENT, SITE_URL


def _soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(storable(html), "lxml")


def notice_links(html: str) -> list[str]:
    """The notices of a list page, each once: the links of the list under every heading."""
    links = []
    for heading in _soup(html).select(f"{CONTENT} h2, {CONTENT} h3"):
        items = heading.find_next_sibling("ul")
        for a in items.find_all("a", href=True) if items else []:
            url = absolute_url(SITE_URL, str(a["href"]))  # relative to the site, not the list
            if url and url.lower().startswith(("http://", "https://")) and not url.endswith("/"):
                links.append(url)
    return list(dict.fromkeys(links))


def attachment_links(html: str) -> list[str]:
    """Every link to a PDF anywhere on the page, in order, repeats included."""
    urls = (
        absolute_url(SITE_URL, href)
        for a in _soup(html).find_all("a", href=True)
        if (href := str(a["href"]).strip()).lower().endswith(".pdf")
    )
    return [url for url in urls if url]


def notice_heading(title: str, issued: datetime | None) -> str:
    """What a notice's chunks are headed with, so that search and the answering model know a
    passage is a notice and when it was issued."""
    return f"Notice, issued {issued:%d %B %Y}: {title}" if issued else f"Notice: {title}"
