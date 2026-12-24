"""Reading a structured reply that may have been cut off."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any


def complete_items(text: str) -> Iterator[dict[str, Any]]:
    """The whole objects of the first list in a JSON reply, up to where it was cut or is broken."""
    decoder = json.JSONDecoder()
    at = text.find("[") + 1
    while at:
        while at < len(text) and text[at] in " \r\n\t,":
            at += 1
        try:
            item, at = decoder.raw_decode(text, at)
        except (ValueError, RecursionError):  # the end, or where it was cut
            return
        if isinstance(item, dict):
            yield item
