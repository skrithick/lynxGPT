from __future__ import annotations

import pytest

from lynxlib.documents import DocumentError, soften_capitals
from lynxlib.documents.feed import feed_items

FEED = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:g="http://base.google.com/ns/1.0"><channel><title>Shop</title>
<item><title>Oak &amp; ash table</title><g:id>7</g:id>
<description><![CDATA[<b>Big</b>]]></description>
</item><item><title/></item></channel></rss>"""


def test_items() -> None:
    table = {"title": "Oak & ash table", "id": "7", "description": "<b>Big</b>"}
    assert feed_items(FEED) == [table, {"title": ""}]


def test_an_entity_reads_no_file() -> None:
    evil = b'<!DOCTYPE rss [<!ENTITY x SYSTEM "file:///etc/hostname">]>'
    [item] = feed_items(evil + b"<rss><item><title>a&x;</title></item></rss>")
    assert item == {"title": "a"}


@pytest.mark.parametrize("body", [FEED[:-30], b"<html><body>Not found</body></html>", b""])
def test_what_is_no_whole_feed_is_refused(body: bytes) -> None:
    with pytest.raises(DocumentError, match="not a feed"):
        feed_items(body)


@pytest.mark.parametrize(
    ("text", "soft"),
    [
        ("HEAD OF SALES AND OPERATIONS L2(CONTRACT)", "Head of Sales and Operations L2(Contract)"),
        ("SAP CPI", "SAP CPI"),
        ("AZURE DEVOPS ENGINEER - VLSI", "Azure DevOps Engineer - VLSI"),
        ("IN HOUSE LAWYER", "IN House Lawyer"),
        ("Senior SAP CONSULTANT", "Senior SAP CONSULTANT"),
    ],
)
def test_soften_capitals(text: str, soft: str) -> None:
    assert soften_capitals(text, keep=["DevOps", "VLSI"]) == soft
