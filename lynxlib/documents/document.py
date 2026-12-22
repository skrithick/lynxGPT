"""What reading a page or a file gives, and the one error for a file that cannot be read."""

from __future__ import annotations

from dataclasses import dataclass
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
    convert: Literal["ocr", "render"] | None = None  # set when the local text is not enough
    selector: str | None = None  # the main content's element, for rendering only that
