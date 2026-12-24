"""Small helpers over document text: hashes, plain forms, contact details, titles and dates."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Iterable
from datetime import datetime
from urllib.parse import unquote


def storable(text: str) -> str:
    """Without what cannot be hashed or stored: lone surrogates are replaced, NULs removed."""
    return re.sub(r"[\ud800-\udfff]", "\ufffd", text).replace("\0", "")


def canonicalize(text: str) -> str:
    """Collapse whitespace and lowercase, so formatting-only differences don't count as changes."""
    return re.sub(r"\s+", " ", text).strip().lower()


def content_hash(*parts: str) -> str:
    """SHA-256 of the parts joined and canonicalized."""
    return hashlib.sha256(canonicalize("".join(parts)).encode("utf-8")).hexdigest()


def digest(text: str) -> str:
    """A short, stable hash of the text exactly as given, unlike `content_hash`.

    128 bits: a clash among millions of texts is not a real risk.
    """
    return hashlib.blake2b(text.encode("utf-8", "replace"), digest_size=16).hexdigest()


def squash(text: str) -> str:
    """On one line, with single spaces. Unlike `clean_text`, it takes nothing for markup."""
    return " ".join(text.split())


def slugify(text: str) -> str:
    """Lower-case ASCII letters and digits, joined by "-"."""
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def fold(text: str) -> str:
    """Lower case without accents, to compare and look up names."""
    if text.isascii():
        return text.lower()
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


_WORD = re.compile(r"[^\W\d_]+")
_SMALL = frozenset(
    [
        "a",
        "an",
        "and",
        "as",
        "at",
        "by",
        "for",
        "from",
        "in",
        "of",
        "on",
        "or",
        "the",
        "to",
        "via",
        "with",
    ]
)


def soften_capitals(text: str, keep: Iterable[str] = ()) -> str:
    """A title WRITTEN ALL IN CAPITALS as Words; any other text comes back unchanged.

    Words of up to three letters stay, as most are abbreviations. `keep` holds the longer ones, and
    names, as they are to be written.
    """
    if not text.isupper():
        return text
    kept = {word.casefold(): word for word in keep}

    def soften(m: re.Match[str]) -> str:
        word = m[0]
        if known := kept.get(word.casefold()):
            return known
        if m.start() and word.lower() in _SMALL:
            return word.lower()
        return word if len(word) <= 3 else word.capitalize()

    return _WORD.sub(soften, text)


_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# shortcut: shapes seen in Indian and US texts, not a full phone grammar; add shapes as found
_PHONE = re.compile(
    r"\+\d[\d ().-]{8,16}\d"  # +91 98765 43210
    r"|(?<![\d.,])[6-9]\d{9}(?!\d)"  # 9876543210
    r"|(?<!\d)[6-9]\d{4}[ -]\d{5}(?!\d)"  # 98765 43210
    r"|(?<!\d)\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}(?!\d)"  # (555) 123-4567
    r"|(?<!\d)0\d{2,4}[ -]\d{6,8}(?!\d)"  # 044-23456789
)


def strip_contacts(text: str, *, keep: re.Pattern[str] | None = None) -> str:
    """Without email addresses and phone numbers. An address stays if `keep` matches its start,
    such as an office's shared mailbox."""
    text = _EMAIL.sub(lambda m: m[0] if keep and keep.match(m[0]) else "", text)
    return _PHONE.sub("", text)


def title_from_url(url: str) -> str:
    """The file name as a title. Well-named files say more than their first line, which is
    often a letterhead, or their metadata, which is often empty."""
    path = url.partition("#")[0].partition("?")[0]
    name = unquote(path.rsplit("/", 1)[-1])
    name = re.sub(r"\.pdf$", "", name, flags=re.IGNORECASE).replace("_", " ")
    return storable(" ".join(name.split()))


def first_line(text: str) -> str:
    """The first line with anything on it, without Markdown heading marks."""
    for line in text.splitlines():
        if line.strip():
            return line.strip().lstrip("#").strip()[:200]
    return ""


_MONTHS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}
_DATE = re.compile(
    r"(?<!\d)(\d{1,2})[./-](\d{1,2})[./-](20\d{2})(?!\d)"  # 07.05.2026, 14/07/2026
    r"|(?<!\d)(\d{1,2})(?:st|nd|rd|th)?\s+"  # 19th June, 2026
    rf"({'|'.join(_MONTHS)})[a-z]*\.?,?\s+(20\d{{2}})",
    re.IGNORECASE,
)


def find_date(text: str, within: int = 1500) -> datetime | None:
    """The first valid date near the top, where a letter or circular puts its issue date.

    Read day first. The result is naive: the text names no time zone.
    """
    for m in _DATE.finditer(text[:within]):
        day, month, year = (m[1], m[2], m[3]) if m[1] else (m[4], _MONTHS[m[5][:3].lower()], m[6])
        try:
            return datetime(int(year), int(month), int(day))  # noqa: DTZ001
        except ValueError:
            continue  # 31.02.2026, or a reference number that only looks like a date
    return None
