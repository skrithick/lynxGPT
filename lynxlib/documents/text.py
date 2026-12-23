"""Small helpers over document text: change hashes, titles and dates."""

from __future__ import annotations

import hashlib
import re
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
