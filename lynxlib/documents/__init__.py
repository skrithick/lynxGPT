"""HTML and PDF documents, read locally; `Converter` handles the ones that need more than that."""

from lynxlib.documents.convert import Converter, Reading
from lynxlib.documents.document import Document, DocumentError
from lynxlib.documents.html import read_html
from lynxlib.documents.parsers import (
    Salary,
    clean_list,
    clean_text,
    detect_remote,
    parse_country,
    parse_posted,
    parse_salary,
)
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
    "Salary",
    "canonicalize",
    "clean_list",
    "clean_text",
    "content_hash",
    "detect_remote",
    "find_date",
    "first_line",
    "parse_country",
    "parse_posted",
    "parse_salary",
    "read_html",
    "read_pdf",
    "title_from_url",
]
