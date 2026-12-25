# ruff: noqa: DTZ001 - found dates are naive by design
from __future__ import annotations

import hashlib
import re
from datetime import datetime
from io import BytesIO

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject

from lynxlib.documents import (
    DocumentError,
    content_hash,
    digest,
    find_date,
    first_line,
    fold,
    read_html,
    read_pdf,
    slugify,
    squash,
    strip_contacts,
    title_from_url,
)

URL = "https://example.org/fees"
FEES = "Fees must be paid by Friday through the bank collect portal. " * 4


def make_pdf(
    *pages: str,
    user_password: str | None = None,
    owner_password: str = "",
    to_unicode: dict[str, str] | None = None,
) -> bytes:
    """A PDF with one line of Helvetica text per page, encrypted if a password is given.

    `to_unicode` gives the font a map saying which text each drawn character stands for.
    """
    writer = PdfWriter()
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    if to_unicode:
        entries = "".join(
            f"<{ord(c):02X}> <{t.encode('utf-16-be', 'surrogatepass').hex()}>\n"
            for c, t in to_unicode.items()
        )
        cmap = DecodedStreamObject()
        cmap.set_data(
            "begincmap 1 begincodespacerange <00> <FF> endcodespacerange "
            f"{len(to_unicode)} beginbfchar\n{entries}endbfchar endcmap".encode()
        )
        font[NameObject("/ToUnicode")] = writer._add_object(cmap)
    for line in pages:
        page = writer.add_blank_page(width=2000, height=200)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
        )
        content = DecodedStreamObject()
        content.set_data(f"BT /F1 12 Tf 10 100 Td ({line}) Tj ET".encode())
        page.replace_contents(content)
    if user_password is not None or owner_password:
        writer.encrypt(user_password or "", owner_password or None, algorithm="AES-256")
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


def test_text_layer_pdf_is_not_a_scan() -> None:
    doc = read_pdf(make_pdf("x" * 150, "y" * 150), "https://example.org/a.pdf")
    assert doc.text == "x" * 150 + "\n" + "y" * 150
    assert doc.fingerprint == doc.text and doc.convert is None and doc.selector is None
    assert doc.title == "a" and doc.url == "https://example.org/a.pdf"


def test_thin_text_layer_is_a_scan_fingerprinted_by_bytes() -> None:
    data = make_pdf("Signed", "")
    scan = read_pdf(data, "https://example.org/scan.pdf")
    assert scan.convert == "ocr" and scan.text.strip() == "Signed"
    assert scan.fingerprint == hashlib.sha256(data).hexdigest()
    changed = read_pdf(make_pdf("Sealed", ""), "https://example.org/scan.pdf")
    assert changed.fingerprint != scan.fingerprint


def test_the_scan_threshold_is_per_page() -> None:
    data = make_pdf("x" * 150, "")
    assert read_pdf(data, URL).convert == "ocr"
    assert read_pdf(data, URL, min_chars_per_page=50).convert is None


def mixed_pdf(*pages: str) -> bytes:
    """A page each: "text", "blank", "shapes" (letters drawn as lines), "picture", "logo", or a
    "form" that draws the shapes."""
    source = PdfReader(BytesIO(make_pdf(*("x" * 900 if p == "text" else "" for p in pages))))
    writer = PdfWriter()
    shapes = b"10 10 m 20 20 l S\n" * 2000
    for kind, page in zip(pages, source.pages, strict=True):
        sheet = writer.add_page(page)
        if kind == "shapes":
            content = DecodedStreamObject()
            content.set_data(shapes)
            sheet.replace_contents(content)
        if kind in ("picture", "logo", "form"):
            drawn = DecodedStreamObject()
            drawn.set_data(shapes if kind == "form" else b"")
            drawn[NameObject("/Subtype")] = NameObject("/Form" if kind == "form" else "/Image")
            size = NumberObject(1000 if kind == "picture" else 50)
            drawn[NameObject("/Width")] = drawn[NameObject("/Height")] = size
            sheet[NameObject("/Resources")] = DictionaryObject(
                {NameObject("/XObject"): DictionaryObject({NameObject("/X"): drawn})}
            )
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


def test_pages_that_show_something_but_hold_no_text_are_found() -> None:
    data = mixed_pdf("text", "blank", "shapes", "text", "picture", "logo", "form", "text")
    doc = read_pdf(data, URL, find_unread=True)
    assert (doc.convert, doc.unread) == ("ocr_pages", (2, 4, 6))
    assert len(PdfReader(BytesIO(doc.excerpt)).pages) == 3
    assert [bool(text) for text in doc.page_texts] == [True, *[False] * 2, True, *[False] * 3, True]
    changed = mixed_pdf("text", "blank", "shapes", "text", "picture", "logo", "shapes", "text")
    assert read_pdf(changed, URL, find_unread=True).fingerprint != doc.fingerprint


def test_unread_pages_are_only_looked_for_when_asked() -> None:
    data = mixed_pdf("text", "shapes")
    assert read_pdf(data, URL).convert is None


def test_blank_pages_and_whole_scans_are_read_as_before() -> None:
    for data in (mixed_pdf("text", "blank"), mixed_pdf("shapes", "picture"), make_pdf("x" * 150)):
        assert read_pdf(data, URL, find_unread=True) == read_pdf(data, URL)


def test_an_excerpt_that_cannot_be_made_leaves_the_text(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_: object) -> bytes:
        raise ValueError("odd file")

    monkeypatch.setattr("lynxlib.documents.pdf._only", fail)
    data = mixed_pdf("text", "shapes")
    assert read_pdf(data, URL, find_unread=True) == read_pdf(data, URL)


def test_corrupt_and_locked_pdfs_raise_one_error() -> None:
    locked = make_pdf("secret", user_password="open-sesame")
    for data in (b"%PDF-nonsense", b"", locked):
        with pytest.raises(DocumentError) as caught:
            read_pdf(data, "https://example.org/bad.pdf")
        assert caught.value.code == "document" and caught.value.http_status == 422
        assert "https://example.org/bad.pdf" in caught.value.message


def test_pdf_without_an_opening_password_is_read() -> None:
    data = make_pdf("x" * 150, owner_password="owner-only")
    assert b"/Encrypt" in data
    assert read_pdf(data, URL).text == "x" * 150


def test_characters_that_cannot_be_stored_are_dropped_from_pdf_text() -> None:
    data = make_pdf("A" + "x" * 150 + "BC", to_unicode={"A": "\ud800", "B": "\0", "C": "\udfff"})
    doc = read_pdf(data, URL)
    assert doc.text == doc.fingerprint == "\ufffd" + "x" * 150 + "\ufffd"
    assert content_hash(doc.fingerprint) == hashlib.sha256(doc.text.encode()).hexdigest()


def test_other_pdf_text_comes_through_unchanged() -> None:
    kept = {"A": "é", "B": "தமிழ்", "C": "\U0001f600"}
    doc = read_pdf(make_pdf("ABC " + "x" * 150, to_unicode=kept), URL)
    assert doc.text == "éதமிழ்\U0001f600 " + "x" * 150


def test_html_main_content_becomes_local_markdown() -> None:
    page = (
        "<html><title> Fees </title><script>x()</script><style>p{}</style><nav>Menu</nav>"
        f"<div class='main'><h2>Hostel fees</h2><p>{FEES}</p><img src='a.jpg'>"
        "<noscript>Enable scripts</noscript>"
        "<table><tr><th>Year</th><th>Fee</th></tr><tr><td>1</td><td>50,000</td></tr></table>"
        "</div></html>"
    )
    doc = read_html(page, URL, selector="div.main")
    assert doc.url == URL and doc.title == "Fees"
    assert doc.convert is None and doc.selector is None and doc.fingerprint == doc.text
    assert doc.text.startswith("## Hostel fees") and "| Year | Fee |" in doc.text
    for dropped in ("Menu", "x()", "p{}", "a.jpg", "Enable scripts"):
        assert dropped not in doc.text
    renamed = read_html(page.replace("Menu", "New menu"), URL, selector="div.main")
    assert renamed.text == doc.text  # a change outside the main content is no change


@pytest.mark.parametrize("selector", [None, "div.absent"])
def test_without_a_matching_selector_the_body_is_read(selector: str | None) -> None:
    page = f"<html><body><nav>Menu</nav><p>{FEES}</p></body></html>"
    doc = read_html(page, URL, selector=selector)
    assert "Menu" in doc.text and doc.title == "" and doc.selector is None


def test_near_empty_page_needs_rendering() -> None:
    page = "<html><title>Fees</title><div class='main'><div id='app'>Loading</div></div></html>"
    doc = read_html(page, URL, selector="div.main")
    assert doc.convert == "render" and doc.selector == "div.main"
    assert doc.text == doc.fingerprint == "Loading"
    unmatched = read_html(page, URL, selector="div.absent")
    assert unmatched.convert == "render" and unmatched.selector is None
    assert read_html(page, URL, min_chars=7).convert is None


def test_links_are_made_absolute() -> None:
    page = (
        f"<p>{FEES}</p><a href=' next.pdf '>next</a> <a href='mailto:a@example.org'>mail</a>"
        " <a href='javascript:void(0)'>js</a>"
    )
    text = read_html(page, "https://example.org/a/page").text
    assert "[next](https://example.org/a/next.pdf)" in text
    assert "[mail](mailto:a@example.org)" in text and "[js](javascript:void(0))" in text


def test_malformed_link_does_not_lose_the_page() -> None:
    page = f"<p>{'a' * 300}</p><a href='http://[bad'>x</a> <a href='ok'>ok</a>"
    doc = read_html(page, URL)
    assert "a" * 300 in doc.text and "[x](http://[bad)" in doc.text
    assert "[ok](https://example.org/ok)" in doc.text


@pytest.mark.parametrize(
    ("url", "title"),
    [
        (
            "https://example.org/n/Class_Room_Allotment_AY_2026-27%20_UG.pdf",
            "Class Room Allotment AY 2026-27 UG",
        ),
        ("https://example.org/n/Fee%20Policy.PDF", "Fee Policy"),
        ("https://example.org/n/Fee.Pdf?download=/x.pdf&v=2", "Fee"),
        ("http://[bad/Fee.pdf", "Fee"),
        ("https://example.org/x.pdf#page=2", "x"),
        ("https://example.org/Room%231.pdf", "Room#1"),
    ],
)
def test_title_is_the_cleaned_filename(url: str, title: str) -> None:
    assert title_from_url(url) == title


def test_first_line_drops_markdown_heading_marks() -> None:
    assert first_line("\n## Fee circular\nbody") == "Fee circular"
    assert first_line(" \n") == ""
    assert first_line("x" * 300) == "x" * 200


def test_hash_ignores_case_and_spacing() -> None:
    assert content_hash("A  b\n") == content_hash("a b") == hashlib.sha256(b"a b").hexdigest()
    assert content_hash("ab", "c") == content_hash("abc")


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("Date: 07.05.2026", datetime(2026, 5, 7)),
        ("Dt:14/07/2026", datetime(2026, 7, 14)),
        ("Dated: 19th June, 2026", datetime(2026, 6, 19)),
        ("31.02.2026", None),
        ("31.02.2026, reissued 1-3-2026", datetime(2026, 3, 1)),
        ("Ref 107.05.20261", None),
        ("x" * 1500 + " 07.05.2026", None),
        ("", None),
    ],
)
def test_find_date(text: str, found: datetime | None) -> None:
    assert find_date(text) == found


def test_find_date_looks_as_far_as_asked() -> None:
    assert find_date("x" * 1500 + " 07.05.2026", within=1600) == datetime(2026, 5, 7)


def test_a_page_the_parser_cannot_handle_raises_one_error() -> None:
    page = "<div>" * 3000 + "deep" + "</div>" * 3000
    with pytest.raises(DocumentError, match=r"example\.org/fees"):
        read_html(page, URL)


def test_characters_that_cannot_be_stored_are_dropped_from_html() -> None:
    doc = read_html(f"<title>a\0b\ud800</title><p>x\ud800y\0z {FEES}</p>", URL)
    assert doc.title == "ab\ufffd"
    assert doc.text.startswith("x\ufffdyz")


def test_a_title_from_a_url_can_be_stored() -> None:
    assert title_from_url("https://example.org/a%00b.pdf") == "ab"


# --- hashes and plain forms -----------------------------------------------------------------------


def test_digest_never_changes() -> None:
    # rows are stored under these: another value would make every one of them new
    assert digest("") == "cae66941d9efbd404e4d88758ea67670"
    assert digest("Fees are due") == digest("Fees are due")
    assert digest("fees are due") != digest("Fees are due")
    assert digest("\ud800") == digest("?")


def test_squash_keeps_what_looks_like_markup() -> None:
    assert squash(" a\n\t<b>\u00a0 c ") == "a <b> c"


def test_slugify() -> None:
    assert slugify("Fees & Dues (2026)") == "fees-dues-2026"
    assert slugify("--") == ""


def test_fold() -> None:
    assert fold("St. Kitts") == "st. kitts"
    assert fold("Bengal\u016bru") == "bengaluru"


def test_strip_contacts() -> None:
    text = "Mail ravi.k@example.org or office@example.org, call +91 98765 43210, by 12.05.2026"
    assert strip_contacts(text) == "Mail  or , call , by 12.05.2026"
    assert "office@example.org" in strip_contacts(text, keep=re.compile("office@"))
    assert strip_contacts("(555) 123-4567 98765 43210 044-23456789").strip() == ""
    assert strip_contacts("Reference 1234567, 9876543210123") == "Reference 1234567, 9876543210123"


def test_what_is_no_content_can_be_left_out() -> None:
    html = "<p>Dr. A</p><div class='x'><a class='x' href='/a/+login'>Edit</a></div><p>Maths</p>"
    assert "Edit" in read_html(html, URL).text
    text = read_html(html, URL, leave_out=".x, a[href*='+login']").text
    assert "Edit" not in text and "Dr. A" in text and "Maths" in text
