"""What a page and its requests gave, as plain requests or a browser saw it."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Reply:
    """One JSON reply and the request that got it."""

    url: str
    method: str
    body: str | None
    data: Any
    # What the page's own request carried beyond a browser's defaults (content type, public keys).
    headers: dict[str, str] = field(default_factory=dict, repr=False)


@dataclass
class PageSource:
    """A page's address and HTML, and the JSON it asked for."""

    url: str
    html: str
    replies: list[Reply] = field(default_factory=list)
