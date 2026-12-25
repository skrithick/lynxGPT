"""What reading a page or a file gives, and the one error for a file that cannot be read."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from lynxlib.core.errors import LynxError


class DocumentError(LynxError):
    """The file is damaged or password-protected."""

    code = "document"
    http_status = 422


@dataclass(frozen=True)
class Document:
    url: str
    title: str
    text: str  # extracted locally
    fingerprint: str  # what change detection hashes
    # Set when the local text is not enough: "ocr" for all of a PDF, "ocr_pages" for some pages.
    convert: Literal["ocr", "ocr_pages", "render"] | None = None
    selector: str | None = None  # the main content's element, for rendering only that
    # For "ocr_pages" only: every page's own text, which pages (from 0) need OCR, and a PDF of
    # just those.
    page_texts: tuple[str, ...] = field(default=(), repr=False)
    unread: tuple[int, ...] = ()
    excerpt: bytes = field(default=b"", repr=False)
