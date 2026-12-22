"""HTML and PDF documents, read locally; `Converter` handles the ones that need more than that."""

from lynxlib.documents.convert import Converter, Reading
from lynxlib.documents.document import Document, DocumentError
from lynxlib.documents.html import read_html
from lynxlib.documents.pdf import read_pdf
from lynxlib.documents.settings import DocumentSettings
from lynxlib.documents.text import (
    canonicalize,
    content_hash,
    find_date,
    first_line,
    title_from_url,
)

__all__ = [
    "Converter",
    "Document",
    "DocumentError",
    "DocumentSettings",
    "Reading",
    "canonicalize",
    "content_hash",
    "find_date",
    "first_line",
    "read_html",
    "read_pdf",
    "title_from_url",
]
