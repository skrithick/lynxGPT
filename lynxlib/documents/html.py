"""A page's main content as Markdown, converted locally."""

from __future__ import annotations

import contextlib
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from markdownify import markdownify

from lynxlib.documents.document import Document


def read_html(
    html: str, url: str, *, selector: str | None = None, min_chars: int = 200
) -> Document:
    """The element `selector` names, else the body, so menus and footers can be left out.

    Content of under `min_chars` characters (a page built by JavaScript, say) needs rendering.
    """
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    chosen = soup.select_one(selector) if selector else None
    main = chosen or soup.body or soup
    for a in main.find_all("a", href=True):
        # Links must work outside the page. One that cannot be parsed stays as written.
        with contextlib.suppress(ValueError):
            a["href"] = urljoin(url, str(a["href"]).strip())
    markdown = markdownify(str(main), heading_style="ATX", strip=["img"]).strip()
    title = soup.title.get_text(strip=True) if soup.title else ""
    thin = len(main.get_text(strip=True)) < min_chars
    return Document(
        url=url,
        title=title,
        text=markdown,
        fingerprint=markdown,
        convert="render" if thin else None,
        selector=selector if thin and chosen is not None else None,
    )
