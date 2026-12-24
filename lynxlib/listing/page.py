"""A page taken apart once, for all that looks into it."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Self

from lynxlib.documents.dom import Element, parse_dom
from lynxlib.documents.embedded import embedded_json
from lynxlib.fetch import absolute_url
from lynxlib.listing.source import PageSource


@dataclass
class Page:
    """A page's tree, its links and the JSON embedded in it."""

    url: str
    html: str
    doc: Element
    links: list[tuple[Element, str]]  # each <a> with its absolute address
    blobs: list[Any]

    @classmethod
    def of(cls, source: PageSource) -> Self:
        doc = parse_dom(source.html)
        base = doc.find(".//base[@href]")
        own = absolute_url(source.url, base.get("href")) if base is not None else None
        root = own or source.url
        links = [
            (a, url)
            for a in doc.iter("a")
            if (url := absolute_url(root, a.get("href"))) and url.startswith("http")
        ]
        return cls(source.url, source.html, doc, links, embedded_json(doc, source.html))
