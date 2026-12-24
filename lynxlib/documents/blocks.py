"""HTML or plain text as clean lines that keep its headings, list items and paragraphs."""

from __future__ import annotations

import html
import re
from collections.abc import Callable

from lxml import etree
from lxml import html as lxml_html

from lynxlib.documents.text import storable

_HEADINGS = frozenset(["h1", "h2", "h3", "h4", "h5", "h6"])
_BLOCKS = _HEADINGS | frozenset(
    [
        "address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt", "fieldset",
        "figure", "footer", "form", "header", "hr", "li", "main", "nav", "ol", "p", "pre",
        "section", "table", "tbody", "td", "th", "thead", "tr", "ul",
    ]
)  # fmt: skip
_DROPPED = frozenset(["script", "style", "noscript", "template", "svg", "button", "iframe"])
_LOOKS_HTML = re.compile(r"<\s*/?\s*(?:p|br|div|li|ul|ol|span|b|strong|h[1-6]|table|em|a)\b", re.I)
_LOOKS_ESCAPED = re.compile(r"&lt;\s*/?\s*(?:p|br|div|li|ul|span|b|strong|h[1-6])\b", re.I)
_ODD = re.compile("[\u200b\u200c\u200d\u2060\ufeff]")
_SPACES = re.compile(r"[^\S\n]+")
_BULLET = re.compile(r"^(?:[-*•·●▪◦‣■□➢➤✓✔]|\u00b7|o(?=\s{2,}))\s*")


def _walk(node: etree._Element, out: list[str]) -> None:
    tag = node.tag if isinstance(node.tag, str) else ""  # comments have a function here
    if tag and tag not in _DROPPED:
        block = tag in _BLOCKS
        if block:
            out.append("\n")
        if tag in _HEADINGS:
            out.append("## ")
        elif tag == "li":
            out.append("- ")
        out.append((node.text or "").replace("\n", " "))
        for child in node:
            _walk(child, out)
        if block:
            out.append("\n")
    out.append((node.tail or "").replace("\n", " "))


def _from_html(markup: str) -> str:
    try:
        try:
            root = lxml_html.fragment_fromstring(markup, create_parent="div")
        except AssertionError:  # a whole page in which the parser finds no single body
            root = lxml_html.document_fromstring(markup)
    except (etree.ParserError, etree.XMLSyntaxError, ValueError):
        return re.sub(r"<[^<>]+>", " ", markup)
    out: list[str] = []
    try:
        _walk(root, out)
    except RecursionError:  # nested past any real page
        return str(root.text_content())
    return "".join(out)


def to_blocks(
    source: object,
    *,
    scrub: Callable[[str], str] | None = None,
    max_chars: int | None = None,
) -> str | None:
    """One block a line: "## " before a heading, "- " before a list item. None when empty.

    `scrub` is applied to each line, to leave out what must not be kept (`strip_contacts`, say).
    """
    if not isinstance(source, str) or not source.strip():
        return None
    text = source
    if not _LOOKS_HTML.search(text) and _LOOKS_ESCAPED.search(text):
        text = html.unescape(text)
    text = _from_html(text) if _LOOKS_HTML.search(text) else html.unescape(text)
    lines: list[str] = []
    marker = ""
    for raw in _SPACES.sub(" ", _ODD.sub("", storable(text))).split("\n"):
        line = (scrub(raw) if scrub else raw).strip()
        prefix = next((p for p in ("## ", "- ") if line.startswith(p.strip() + " ")), "")
        line = line.removeprefix(prefix)
        if line in ("-", "##"):  # its text sits in a block of its own: <li><p>text</p></li>
            marker = f"{line} "
            continue
        if _BULLET.match(line):
            line, prefix = _BULLET.sub("", line), "- "
        line = line.strip()
        if not line:
            continue
        line = (prefix or marker) + line
        marker = ""
        if not lines or lines[-1] != line:
            lines.append(line)
    return "\n".join(lines)[:max_chars].strip() or None
