"""Pure parsers for scraped values: salary, posting date, remote flag, place and plain text."""

from __future__ import annotations

import html
import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, Overflow
from functools import lru_cache
from typing import Any

from lynxlib.documents import places

_TAG = re.compile(r"<[^<>]+>")
_ODD = re.compile("[\u00a0\u200b\u200c\u200d\u2060\ufeff]")
_WS = re.compile(r"\s+")
_LIST_SEPARATORS = re.compile(r"[,;|\n]")


def clean_text(v: object) -> str | None:
    """Plain, whitespace-collapsed text or None."""
    if isinstance(v, bool):
        return None
    try:  # both refuse a number of thousands of digits
        if isinstance(v, int | float):
            v = str(v)
        if not isinstance(v, str):
            return None
        s = html.unescape(v)
    except ValueError:
        return None
    s = _TAG.sub(" ", s)
    s = _WS.sub(" ", _ODD.sub(" ", s)).strip()
    return s or None


def clean_list(v: object) -> list[str]:
    """Cleaned items of a list or delimited string, in order, without case-insensitive repeats."""
    if isinstance(v, str):
        items: list[object] = list(_LIST_SEPARATORS.split(v))
    elif isinstance(v, list | tuple):
        items = list(v)
    else:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        s = clean_text(item)
        if s and s.casefold() not in seen:
            seen.add(s.casefold())
            out.append(s)
    return out


_SYMBOLS = {"$": "USD", "€": "EUR", "£": "GBP", "₹": "INR", "¥": "JPY"}
_CODES = re.findall(r"\w+", "USD EUR GBP INR CAD AUD JPY CHF SGD")
_CODE_RE = re.compile(rf"\b({'|'.join(_CODES)})\b", re.I)
_NUM_RE = re.compile(r"(?<![\w.,])(\d[\d,]*(?:\.\d+)?)([km])?(?!\w)", re.I)
_PERIOD_RE = re.compile(
    r"\b(year|yr|annum|annual|annually|pa|month|monthly|mo|week|weekly|wk|day|daily|"
    r"hour|hourly|hr)\b",
    re.I,
)
_PERIODS = {
    "year": "year", "yr": "year", "annum": "year", "annual": "year", "annually": "year",
    "pa": "year", "month": "month", "monthly": "month", "mo": "month", "week": "week",
    "weekly": "week", "wk": "week", "day": "day", "daily": "day", "hour": "hour",
    "hourly": "hour", "hr": "hour",
}  # fmt: skip
_UP_TO = re.compile(r"\b(up to|max|maximum|under|below)\b", re.I)
_FROM = re.compile(r"\b(from|min|minimum|starting|over|above)\b", re.I)
_MULT = {"k": Decimal(1000), "m": Decimal(1_000_000)}


@dataclass(frozen=True)
class Salary:
    min: Decimal | None
    max: Decimal | None
    currency: str | None
    period: str | None


def _parse_salary(text: str) -> Salary | None:
    nums = [(Decimal(m[1].replace(",", "")), (m[2] or "").lower()) for m in _NUM_RE.finditer(text)][
        :2
    ]
    if not nums:
        return None
    if len(nums) == 2 and not nums[0][1] and nums[1][1]:
        nums[0] = (nums[0][0], nums[1][1])
    try:
        vals = [v * _MULT.get(s, Decimal(1)) for v, s in nums]
    except Overflow:  # more digits than a Decimal's exponent holds
        return None
    currency = next((c for sym, c in _SYMBOLS.items() if sym in text), None)
    if not currency and (cm := _CODE_RE.search(text)):
        currency = cm.group(1).upper()
    pm = _PERIOD_RE.search(text)
    period = _PERIODS[pm.group(1).lower()] if pm else None
    if period is None:
        period = "year" if vals[0] >= 10000 else "hour" if vals[0] < 300 else None
    if len(vals) == 1:
        if _UP_TO.search(text):
            lo, hi = None, vals[0]
        elif _FROM.search(text):
            lo, hi = vals[0], None
        else:
            lo = hi = vals[0]
    else:
        lo, hi = min(vals), max(vals)
    return Salary(lo, hi, currency, period)


MAX_SALARY = Decimal(10**9)  # more is a misreading
_INDIAN_UNITS = {"l": 100_000, "c": 10_000_000}
_AMOUNT = r"\d[\d,]*(?:\.\d+)?"
_UNIT = r"lpa|l\.p\.a\.?|lakhs?|lacs?|lac|crores?|cr|l"
_INDIAN = re.compile(
    rf"(?<![\w.,])({_AMOUNT})\s*({_UNIT})?\s*(?:(?:-|–|—|to)\s*(?:₹|rs\.?|inr)?\s*({_AMOUNT})\s*)?"
    rf"({_UNIT})\b",
    re.I,
)
_INDIAN_PERIOD = re.compile(
    r"\b(?:month|monthly|p\.?m\.?|hour|hourly|day|daily|week|weekly)\b", re.I
)
_RUPEES = re.compile(r"₹|\brs\b\.?|\binr\b|\brupees?\b", re.I)
_PER_MONTH = re.compile(r"\bp\.?\s?m\b\.?", re.I)


def _indian_amount(number: str, unit: str) -> Decimal:
    return Decimal(number.replace(",", "")) * _INDIAN_UNITS[unit[0].lower()]


def _parse_indian_salary(text: str) -> Salary | None:
    if m := _INDIAN.search(text):
        first, first_unit, second, unit = m.groups()
        try:
            low = _indian_amount(first, first_unit or unit)
            high = _indian_amount(second, unit) if second else low
        except Overflow:
            return None
        # "Up to 12 LPA" and "from 5 LPA" are read from the words, as for any other salary
        shape = _parse_salary(f"{text[: m.start()][-20:]} 50000")
        p = _INDIAN_PERIOD.search(text)
        period = "month" if p and p[0][0].lower() in "mp" else "year"
        one_sided = second is None and shape is not None
        found = Salary(
            None if one_sided and shape and shape.min is None else min(low, high),
            None if one_sided and shape and shape.max is None else max(low, high),
            "INR",
            period,
        )
    else:
        parsed = _parse_salary(_PER_MONTH.sub(" month", text))
        if parsed is None:
            return None
        currency = parsed.currency or ("INR" if _RUPEES.search(text) else None)
        found = Salary(parsed.min, parsed.max, currency, parsed.period)
    top = max(found.min or Decimal(0), found.max or Decimal(0))
    # "10" with no currency or unit is a grade or a count, not pay
    if not 0 < top <= MAX_SALARY or (top < 100 and found.currency in (None, "INR")):
        return None
    return found


@lru_cache(maxsize=8192)
def parse_salary(text: str | None, *, indian: bool = False) -> Salary | None:
    """Parse a free-text salary into a range, currency and period.

    `indian` also reads it as Indian texts write it (lakh, LPA, crore, "Rs 25000 pm"), and gives
    None for an amount that nobody would be paid: a bare "10", or more than `MAX_SALARY`.
    """
    if not text:
        return None
    return _parse_indian_salary(text) if indian else _parse_salary(text)


_AGO = re.compile(r"(\d+|an?)\+?\s*(minute|min|hour|hr|day|week|month)s?\b.*\bago\b")
_AGO_UNIT = {
    "minute": timedelta(minutes=1), "min": timedelta(minutes=1), "hour": timedelta(hours=1),
    "hr": timedelta(hours=1), "day": timedelta(days=1), "week": timedelta(weeks=1),
    "month": timedelta(days=30),
}  # fmt: skip
_FORMATS = ("%b %d, %Y", "%B %d, %Y", "%b %d %Y", "%B %d %Y", "%d %B %Y", "%d %b %Y", "%m/%d/%Y")
_PREFIX = re.compile(r"^((posted|on|date)\b[:\s]*)+", re.I)
# A posting date is a short label, and _AGO slows down quadratically on long text.
_MAX_DATE_CHARS = 200


def _absolute(s: str) -> datetime | None:
    if s.isdecimal() and len(s) in (10, 13):
        return datetime.fromtimestamp(int(s) / (1000 if len(s) == 13 else 1), UTC)
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        pass
    for fmt in _FORMATS:
        try:
            return datetime.strptime(s, fmt)  # noqa: DTZ007
        except ValueError:
            continue
    return None


def parse_posted(text: str | None, now: datetime) -> datetime | None:
    """Parse absolute or relative posting dates to tz-aware UTC."""
    s = (text or "").strip()
    if len(s) > _MAX_DATE_CHARS:
        return None
    s = _PREFIX.sub("", s).strip()
    if not s:
        return None
    low = s.lower()
    if low in ("today", "just now", "now"):
        return now
    if low == "yesterday":
        return now - timedelta(days=1)
    if m := _AGO.search(low):
        try:
            n = 1 if m[1].startswith("a") else int(m[1])
            return now - n * _AGO_UNIT[m[2]]
        except (ValueError, OverflowError):  # a count no date can hold
            return None
    dt = _absolute(s)
    if dt is None:
        return None
    try:
        dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    except OverflowError:  # the offset takes it outside the years a datetime holds
        return None
    return None if dt - now > timedelta(days=1) else dt


_REMOTE = re.compile(r"\b(remote|work from home|wfh|anywhere|distributed)\b", re.I)
_NOT_REMOTE = re.compile(r"\b(no|not|non)[\s-]+remote\b", re.I)


def detect_remote(*texts: str | None) -> bool:
    """True when any text signals remote work (and is not negated)."""
    return any(_REMOTE.search(_NOT_REMOTE.sub(" ", t)) for t in texts if t)


def _plain(text: str) -> str:
    """Lower case without accents, so "Karnātaka" and "Karnataka" compare equal."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c)).replace(".", "")


def _table(spec: dict[str, str]) -> dict[str, str]:
    return {_plain(name): code for code, names in spec.items() for name in names.split("|")}


_COUNTRIES = _table(places.COUNTRIES)
_STATES = frozenset(places.STATES.split())
_INDIA_MARKED = re.compile(
    r"\bindia\b|\bind\b"  # "Bengaluru, India", "Bengaluru, IND-29, IND, 560035"
    r"|^\W*in\s*,"  # "IN, TN, Chennai" (country first)
    rf"|,\s*(?:{'|'.join(sorted(places.INDIA_CODES))})\s*,\s*in\s*$"  # "Salem, TN, IN"
)
_NAMED = {
    **_table(places.STATE_NAMES),
    **_table(places.CITIES),
    **_COUNTRIES,
    **_table(places.INDIA),
}
_NAMED_RE = re.compile(
    r"\b(" + "|".join(sorted((n for n in _NAMED if len(n) > 3), key=len, reverse=True)) + r")\b"
)
_REMOTE_CC = re.compile(r"\bremote\s*[-–:(]\s*([a-z]{2})\b")
_TOKEN_SEPARATORS = re.compile(r"[,/|()\-–—;:·]")
_CODE_SET = frozenset(_COUNTRIES.values())


def _one_place(low: str) -> str | None:
    if _INDIA_MARKED.search(low):
        return "IN"
    if (m := _REMOTE_CC.search(low)) and (c := m[1].upper()) in _CODE_SET:
        return c
    toks = [t.strip(" '\"[]") for t in _TOKEN_SEPARATORS.split(low)]
    if places.INDIA_OFFICES.intersection(toks):
        return "IN"
    # a country named last decides, whatever the city's name ("Kochi, Japan")
    if toks[-1] in _COUNTRIES:
        return _COUNTRIES[toks[-1]]
    # a known city wins over a trailing 2-letter code ("Berlin, DE", "Pune, IN", "Chennai, TN")
    if len(toks) > 1 and (m := _NAMED_RE.search(toks[0])):
        code = _NAMED[m[1]]
        # "Delhi, NY" is American, while "Pune, IN" and "Navi Mumbai(MA)" are not
        foreign = "," in low and toks[1] in _STATES - places.INDIA_CODES - {"in"}
        return "US" if code == "IN" and foreign else code
    for i in range(len(toks) - 1, -1, -1):
        t = toks[i]
        if i > 0 and t in _STATES:
            return "US"
        if i > 0 and t in places.PROVINCES:
            return "CA"
        if t in _COUNTRIES:
            return _COUNTRIES[t]
    if m := _NAMED_RE.search(low):
        return _NAMED[m[1]]
    # names too short to search for safely, such as Goa, must be the whole token
    return next((_NAMED[t] for t in toks if t in _NAMED), None)


@lru_cache(maxsize=8192)
def parse_country(location: str | None, *, prefer: str | None = None) -> str | None:
    """ISO alpha-2 country code from free-text location, or None.

    Of several places, the one in `prefer` (also an upper-case ISO alpha-2 code) wins if there
    is one, and otherwise the first that is recognised.
    """
    if not location:
        return None
    found: list[str] = []
    for place in places.SEPARATORS.split(location):
        if places.is_american_town(place):
            found.append("US")
            continue
        # again, as some characters are separators only in their plain form
        found += [c for p in places.SEPARATORS.split(_plain(place)) if (c := _one_place(p))]
    if prefer in found:
        return prefer
    return found[0] if found else None


# --- places in JSON -------------------------------------------------------------------------------

# Names a key may have, best first, compared in lower case without punctuation.
_PLACE_NAMES = ("fulllocation", "displayname", "name", "label", "title", "text", "address", "value")
_PLACE_PARTS = (
    ("city", "locality", "addresslocality", "town"),
    ("state", "region", "addressregion", "province", "countrysubdivision", "statecode"),
    ("country", "addresscountry", "countryname", "countrycode"),
)
_MAX_NESTING = 20  # lists in lists, which are nobody's address


def address_text(value: dict[str, Any]) -> str | None:
    """City, state and country as one text, from the keys of an object that name them."""
    return _address(value, 0)


def _address(value: dict[str, Any], depth: int) -> str | None:
    low = {_key(k): v for k, v in value.items()}
    parts = [
        next((p for n in names if (p := _place(low.get(n), depth + 1))), None)
        for names in _PLACE_PARTS
    ]
    return ", ".join(dict.fromkeys(p for p in parts if p)) or None


def place_text(value: object) -> str | None:
    """A location in words, from a string, an object with a city and country, or a list of them."""
    return _place(value, 0)


def _place(value: object, depth: int) -> str | None:
    if isinstance(value, list) and depth < _MAX_NESTING:
        found = [p for v in value[:30] if (p := _place(v, depth + 1))]
        return "; ".join(dict.fromkeys(found)) or None
    if isinstance(value, dict) and depth < 4:
        if joined := _address(value, depth):
            return joined
        low = {_key(k): v for k, v in value.items()}
        return next((p for n in _PLACE_NAMES if (p := _place(low.get(n), depth + 1))), None)
    if not isinstance(value, str):
        return None
    text = clean_text(value)
    if not text or text.startswith("$"):  # "$3a" points at another row of a page's data
        return None
    is_link = " " not in text and text.startswith(("http://", "https://", "/"))
    return None if is_link else text[:300]


def _key(name: object) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name).lower())
