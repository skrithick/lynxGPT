"""RSS feeds: every item of a site in one file."""

from __future__ import annotations

from lxml import etree

from lynxlib.documents.document import DocumentError


def feed_items(body: bytes) -> list[dict[str, str]]:
    """The items of an RSS feed, each as the text of its elements by their name without prefix.

    Raises `DocumentError` when it is no whole feed: one cut short must not pass for a short one.
    Parsing takes a second for some 80 MB, so run it in a thread.
    """
    parser = etree.XMLParser(huge_tree=True, resolve_entities=False, no_network=True)
    try:
        root = etree.fromstring(body, parser)
    except (etree.XMLSyntaxError, ValueError) as exc:
        raise DocumentError(f"not a feed: {exc}") from None
    if etree.QName(root).localname != "rss":
        raise DocumentError("not a feed: no <rss> element")
    return [
        {etree.QName(c).localname: c.text or "" for c in item if isinstance(c.tag, str)}
        for item in root.iter("item")
    ]
