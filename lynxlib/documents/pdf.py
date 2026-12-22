"""PDF text: the embedded text layer, which costs nothing to read."""

from __future__ import annotations

import hashlib
from io import BytesIO

from pypdf import PdfReader

from lynxlib.documents.document import Document, DocumentError
from lynxlib.documents.text import storable, title_from_url


def read_pdf(data: bytes, url: str, *, min_chars_per_page: int = 100) -> Document:
    """The text layer. One too thin for its pages (a scan) needs OCR, and is fingerprinted
    by the file's bytes."""
    try:
        reader = PdfReader(BytesIO(data))
        pages = [page.extract_text() or "" for page in reader.pages]
    except Exception as exc:  # a damaged file makes pypdf raise far more than its own errors
        raise DocumentError(f"Cannot read the PDF at {url}: {exc}") from exc
    text = storable("\n".join(pages))
    scan = len(text.strip()) < min_chars_per_page * max(len(pages), 1)
    return Document(
        url=url,
        title=title_from_url(url),
        text=text,
        fingerprint=hashlib.sha256(data).hexdigest() if scan else text,
        convert="ocr" if scan else None,
    )
