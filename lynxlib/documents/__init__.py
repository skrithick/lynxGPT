"""HTML and PDF documents, read locally; `Converter` handles the ones that need more than that."""

from lynxlib.documents.blocks import to_blocks
from lynxlib.documents.convert import Converter, Reading
from lynxlib.documents.document import Document, DocumentError
from lynxlib.documents.html import read_html
from lynxlib.documents.parsers import (
    Salary,
    address_text,
    clean_list,
    clean_text,
    detect_remote,
    parse_country,
    parse_posted,
    parse_salary,
    place_text,
)
from lynxlib.documents.pdf import read_pdf
from lynxlib.documents.places import canonical_city, cities
from lynxlib.documents.settings import DocumentSettings
from lynxlib.documents.text import (
    canonicalize,
    content_hash,
    digest,
    find_date,
    first_line,
    fold,
    slugify,
    soften_capitals,
    squash,
    strip_contacts,
    title_from_url,
)

__all__ = [
    "Converter",
    "Document",
    "DocumentError",
    "DocumentSettings",
    "Reading",
    "Salary",
    "address_text",
    "canonical_city",
    "canonicalize",
    "cities",
    "clean_list",
    "clean_text",
    "content_hash",
    "detect_remote",
    "digest",
    "find_date",
    "first_line",
    "fold",
    "parse_country",
    "parse_posted",
    "parse_salary",
    "place_text",
    "read_html",
    "read_pdf",
    "slugify",
    "soften_capitals",
    "squash",
    "strip_contacts",
    "title_from_url",
    "to_blocks",
]
