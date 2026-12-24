"""A page as an lxml tree: its visible text, what is menu or footer, and its main content.

lxml has no types, so an element is `Any` here.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from lxml import etree
from lxml import html as lxml_html

from lynxlib.documents.text import squash

Element = Any

FULL_TEXT_CHARS = 500  # a text shorter than this is a teaser of about 300, not the whole
MAX_MAIN_CHARS = 200_000

_SILENT = frozenset(["script", "style", "noscript", "template", "svg", "head"])
_BOT_CHECK = re.compile(
    r"verify (?:that )?you are (?:a )?human|are you a robot|checking your browser|access denied"
    r"|unusual traffic|enable javascript and cookies|attention required|pardon our interruption"
    r"|just a moment\.\.\.|request unsuccessful\. incapsula",
    re.I,
)
_JUNK = re.compile(
    r"related|similar|recommend|social|cookie|consent|breadcrumb|newsletter|modal|popup"
    r"|share-|-share|application-form|apply-form|sr-only|visually-hidden",
    re.I,
)


def parse_dom(html: str) -> Element:
    """The document element; an empty page for what cannot be read."""
    parser = lxml_html.HTMLParser(encoding="utf-8")
    try:
        # As bytes: lxml refuses a string that names its own encoding.
        doc = lxml_html.document_fromstring(html.encode("utf-8", "replace"), parser=parser)
    except (etree.ParserError, etree.XMLSyntaxError, ValueError):
        doc = lxml_html.document_fromstring("<html><body></body></html>")
    return doc


def outer_html(node: Element) -> str:
    """The markup of an element, itself included."""
    return str(etree.tostring(node, encoding="unicode", method="html", with_tail=False))


def visible_strings(node: Element) -> Iterator[tuple[str, Element]]:
    """Each piece of visible text under a node, with the element it sits in."""
    stack: list[tuple[Element, bool]] = [(node, False)]
    while stack:
        el, tail = stack.pop()
        if tail:
            if el.tail and (text := squash(el.tail)):
                yield text, el.getparent()
            continue
        if not isinstance(el.tag, str) or el.tag in _SILENT:
            continue
        if el.text and (text := squash(el.text)):
            yield text, el
        for child in reversed(el):
            stack.append((child, True))
            stack.append((child, False))


def visible_text(node: Element) -> str:
    """All visible text under a node on one line."""
    return " ".join(text for text, _ in visible_strings(node))


def naming_attributes(el: Element) -> str:
    """The attributes that say what an element is for: class, id and the like, in one string."""
    return " ".join(
        str(el.get(k)) for k in ("class", "id", "itemprop", "data-automation-id") if el.get(k)
    )


def in_chrome(el: Element) -> bool:
    """Inside a menu, a header or a footer. A card (<li>, <article>) in a header is not."""
    # shortcut: a header inside a card counts as the page's own, so a list whose links are all in
    # one is missed; look past it to the card when such sites matter
    in_card = False
    for up in el.iterancestors():
        if up.tag == "main":  # even inside a <nav> that someone forgot to close
            return False
        if up.tag in ("nav", "footer") or up.get("role") in ("navigation", "contentinfo"):
            return True
        if up.tag == "header" and not in_card:
            return True
        in_card = in_card or up.tag in ("article", "li")
    return False


def in_footer(el: Element) -> bool:
    """Inside the footer of the page or of a part of it."""
    return any(up.tag == "footer" or up.get("role") == "contentinfo" for up in el.iterancestors())


def is_bot_check(html: str) -> bool:
    """True for a page that is a check for robots and little else."""
    if len(html) > 60_000 or not _BOT_CHECK.search(html):
        return False
    return len(visible_text(parse_dom(html))) < 1_500


def _drop(el: Element) -> None:
    if el.getparent() is not None:
        el.drop_tree()


def main_html(
    doc: Element, *, text_area: re.Pattern[str] | None = None, min_chars: int = 200
) -> str | None:
    """The markup of a page's own content, without menus, forms and lists of other pages.

    `text_area` matches the class or id of the element that holds the text on pages that have one.
    None when fewer than `min_chars` are left, as on a page that did not render. Takes `doc` apart.
    """
    body = doc.find("body")
    root = next((el for el in doc.iter("main")), None)
    if root is None or len(visible_text(root)) < min_chars:
        root = body
    if root is None:
        return None
    for el in list(root.iter("script", "style", "noscript", "nav", "footer", "form", "aside",
                             "iframe", "svg", "button", "template", "dialog", "i")):  # fmt: skip
        _drop(el)
    for el in list(root.iter("header")):
        if not any(True for _ in el.iter("h1")):
            _drop(el)
    for el in list(root.iter("div", "section", "ul", "ol", "span", "p")):
        if el is root:
            continue
        links = list(el.iter("a"))
        size = len(visible_text(el)) if links else 0
        linked = sum(len(squash(a.text_content())) for a in links)
        if (
            el.get("aria-hidden") == "true"
            or _JUNK.search(naming_attributes(el))
            or (len(links) >= 3 and linked > 0.6 * size)
        ):
            _drop(el)
    if text_area is not None:
        whole = len(visible_text(root))
        areas = [
            el
            for el in root.iter()
            if isinstance(el.tag, str) and text_area.search(naming_attributes(el))
        ]
        best = max(areas, key=lambda el: len(visible_text(el)), default=None)
        if best is not None and len(visible_text(best)) >= max(FULL_TEXT_CHARS, 0.5 * whole):
            root = best
    if len(visible_text(root)) < min_chars:
        return None
    return outer_html(root)[:MAX_MAIN_CHARS]
