"""PDF text: the embedded text layer, which costs nothing to read, and what it leaves out."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from io import BytesIO
from typing import Any

from pypdf import PageObject, PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject

from lynxlib.core.log import get_logger
from lynxlib.documents.document import Document, DocumentError
from lynxlib.documents.text import storable, title_from_url

log = get_logger("documents")

# A page without text is blank below both. Measured on some 170 such pages: logos have fewer
# pixels, rules and frames fewer bytes, and letters drawn as shapes hundreds of kilobytes.
_PICTURE_PIXELS = 100_000
_DRAWING_BYTES = 20_000


def read_pdf(
    data: bytes, url: str, *, min_chars_per_page: int = 100, find_unread: bool = False
) -> Document:
    """The text layer. One too thin for its pages (a scan) needs OCR, and is fingerprinted
    by the file's bytes. With `find_unread`, so does a file with enough text in which single
    pages have too little and yet show something: only those pages are then to be read."""
    try:
        reader = PdfReader(BytesIO(data))
        pages = [page.extract_text() or "" for page in reader.pages]
    except Exception as exc:  # a damaged file makes pypdf raise far more than its own errors
        raise DocumentError(f"Cannot read the PDF at {url}: {exc}") from exc
    text = storable("\n".join(pages))
    scan = len(text.strip()) < min_chars_per_page * max(len(pages), 1)
    if find_unread and not scan:
        thin = [i for i, page in enumerate(pages) if len(page.strip()) < min_chars_per_page]
        try:
            unread = tuple(i for i in thin if _shows_something(reader.pages[i]))
            excerpt = _only(reader, unread) if unread else b""
        except Exception as exc:  # as above; the text there is must not be lost with it
            log.warning("pdf.pages_unread", "Pages left unread", url=url, reason=type(exc).__name__)
            unread = ()
        if unread:
            return Document(
                url=url,
                title=title_from_url(url),
                text=text,
                fingerprint=hashlib.sha256(data).hexdigest(),
                convert="ocr_pages",
                page_texts=tuple(storable(page) for page in pages),
                unread=unread,
                excerpt=excerpt,
            )
    return Document(
        url=url,
        title=title_from_url(url),
        text=text,
        fingerprint=hashlib.sha256(data).hexdigest() if scan else text,
        convert="ocr" if scan else None,
    )


def _shows_something(page: PageObject) -> bool:
    drawn = _stream_bytes(page.get("/Contents"))
    for item in _drawn_objects(page.get("/Resources"), set()):
        if item.get("/Subtype") == "/Image":
            if int(item.get("/Width", 0)) * int(item.get("/Height", 0)) >= _PICTURE_PIXELS:
                return True
        else:
            drawn += _stream_bytes(item)
    return drawn >= _DRAWING_BYTES


def _stream_bytes(contents: Any) -> int:
    contents = contents.get_object() if contents is not None else None
    if contents is None:
        return 0
    if isinstance(contents, ArrayObject):
        return sum(_stream_bytes(part) for part in contents)
    return len(contents.get_data())


def _drawn_objects(resources: Any, seen: set[int]) -> Iterator[Any]:
    """The images and forms a page may draw, those inside forms included, each once."""
    resources = resources.get_object() if resources is not None else None
    if not isinstance(resources, DictionaryObject):
        return
    objects = resources.get("/XObject", DictionaryObject()).get_object()
    for reference in objects.values():
        item = reference.get_object()
        if id(item) not in seen:
            seen.add(id(item))
            yield item
            yield from _drawn_objects(item.get("/Resources"), seen)


def _only(reader: PdfReader, pages: tuple[int, ...]) -> bytes:
    writer = PdfWriter()
    for i in pages:
        writer.add_page(reader.pages[i])
    out = BytesIO()
    writer.write(out)
    return out.getvalue()
