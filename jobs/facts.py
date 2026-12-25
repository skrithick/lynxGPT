"""The facts that become filters: what each may be, and whether a posting has the words for it.

The model reads them (`layout.py`), since only a reader can tell a benefit from a product, or a
night shift one works from one that one supervises. A wrong fact is worse than none, so `checked`
drops each that the posting's own words do not back.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from typing import Any

DEGREES = ("school", "diploma", "bachelors", "masters", "phd")  # lowest first
SHIFTS = ("day", "evening", "night", "rotating")
INDUSTRIES = (
    "IT & Software", "Banking & Financial Services", "Insurance",
    "Consulting & Professional Services", "Healthcare", "Pharma & Biotech",
    "Semiconductors & Electronics", "Automotive",
    "Aerospace & Defence", "Machinery & Industrial Equipment", "Oil, Gas & Power",
    "Chemicals & Materials", "Metals & Mining", "Construction & Real Estate", "Consumer Goods",
    "Food & Beverages", "Retail & E-commerce", "Logistics & Transport", "Travel & Hospitality",
    "Telecom", "Media & Entertainment", "Education", "Staffing & Outsourcing",
    "Government & Non-profit",
)  # fmt: skip


def _words(patterns: Mapping[str, str]) -> dict[str, re.Pattern[str]]:
    return {name: re.compile(pattern, re.I) for name, pattern in patterns.items()}


# (?-i:...) is for abbreviations that are other words in small letters: "be", "it".
_DEGREE = _words({
    "school": r"\b(?:10|12)\s?th\b|\bxii?(?:th)?\b|\bh\.?s\.?c\b|\bs\.?s\.?l?\.?c\b"
    r"|\bhigh[\s-]school|\bhigher secondary|\bintermediate\b|\bmatric|\bplus two\b|\bged\b",
    "diploma": r"\bdiploma|\bpolytechnic|(?-i:\bITI\b|\bI\.T\.I\b)",
    "bachelors": r"\bbachelor|\bbaccalaureate|\bb\.?\s?tech|\bb\.\s?e\b"
    r"|(?-i:\bB\.?E\b|\bB\.?[AS]\b)|\bb\.?\s?(?:sc|com|pharm|arch|ed)\b|\b(?:bba|bca|bbm|bms|mbbs|bds|ll\.?b)\b"
    r"|(?<!post)(?<!post[\s-])\bgraduat|\bunder[\s-]?graduate|\bdegree\b|\buniversity\b",
    "masters": r"\bmaster|\bm\.?\s?tech|(?-i:\bM\.?[ESA]\b)|\bm\.?\s?(?:sc|com|pharm|arch|ed)\b"
    r"|\b(?:mba|mca|pgdm|pgdbm|msw|ll\.?m)\b|\bpost[\s-]?graduat|(?-i:\bPG\b)|\bgraduate degree",
    "phd": r"\bph\.?\s?d|\bdoctora",
})  # fmt: skip
_BRANCH = _words({
    "Computer Science & IT": r"\bcomputer|\bcomputing\b"
    r"|\binformation (?:technology|systems?|science)|\bsoftware\b"
    r"|(?-i:\bCSE?\b|\bIT\b)|\b(?:mca|bca)\b",
    "Data Science & AI": r"\bdata (?:science|analytics)|\bartificial intelligence"
    r"|\bmachine learning|(?-i:\bAI\b|\bML\b)",
    "Electronics & Communication": r"\belectronics?\b|\btele-?com|\bcommunications?\b"
    r"|(?-i:\bECE?\b|\bENTC\b|\bE&TC\b|\bE&C\b|\bVLSI\b)",
    "Electrical": r"\belectrical\b|(?-i:\bEEE?\b)",
    "Instrumentation": r"\binstrumentation\b",
    "Mechanical": r"\bmechanical\b|\bmechatronics\b|(?-i:\bMECH\b|\bMech\b)",
    "Automobile": r"\bautomo(?:bile|tive)\b",
    "Aerospace": r"\baerospace\b|\baeronautic",
    "Civil": r"\bcivil\b|\bstructural\b",
    "Chemical": r"\bchemical\b|\bpetro(?:leum|chemical)",
    "Metallurgy & Materials": r"\bmetallurg|\bmaterials?\b",
    "Production & Industrial": r"\bproduction\b|\bindustrial\b|\bmanufacturing\b",
    "Architecture & Design": r"\barchitecture\b|\bb\.?\s?arch\b|\bdesign\b",
    "Mathematics & Statistics": r"\bmath|\bstatistic",
    "Physics & Chemistry": r"\bphysics\b|\bchemistry\b",
    "Life Sciences & Pharmacy": r"\blife[\s-]?sciences?|\bbio|\bmicrobio|\bpharm"
    r"|\bzoology\b|\bbotany\b",
    "Medicine & Nursing": r"\bmbbs\b|\bmedic|\bnursing\b|\bbds\b|\bphysiotherap",
    "Commerce & Finance": r"\bcommerce\b|\bfinanc|\baccount|\beconomics\b|\b[bm]\.?\s?com\b|\btax",
    "Business & Management": r"\bbusiness\b|\bmanagement\b|\bmarketing\b|\bhuman resources?\b"
    r"|\b(?:mba|bba|pgdm)\b",
    "Law": r"\blaws?\b|\blegal\b|\bll\.?[bm]\b",
    "Arts & Humanities": r"\barts\b|\bhumanities\b|\benglish\b|\bjournalism\b|\bpsychology\b"
    r"|\bliterature\b|\bcommunications?\b|(?-i:\bB\.?A\b)",
    "Any engineering": r"\bengineering\b|\bb\.?\s?tech|(?-i:\bB\.?E\b)",
})  # fmt: skip
_BENEFIT = _words({
    "Health insurance": r"\b(?:health|medical)\b.{0,40}(?:insurance|cover|benefit|plan)|\bmediclaim"
    r"|\bhealth[\s-]?care\b|(?-i:\bGMC\b)|\binsurance\b.{0,40}\b(?:health|medical)",
    "Life or accident insurance": r"\b(?:life|accident\w*|term)\b.{0,25}insurance"
    r"|(?-i:\bGPA\b|\bGTL\b)|insurance\b.{0,40}\b(?:life|accident)",
    "Bonus": r"\bbonus|\bincentives?\b|\bvariable pay|\bprofit[\s-]sharing|\bcommissions?\b",
    "Company stock": r"\bes[op]ps?\b|\bstock|\brsus?\b|\bshares?\b|\bequity\b",
    "Retirement savings": r"\bprovident|\bgratuity|\bretir|\bpension|(?-i:\bE?PF\b|\bNPS\b)|\b401",
    "Paid leave": r"(?<!medical )\bleaves?\b|\btime[\s-]off\b|\bpto\b|\bvacation|\bholidays?\b",
    "Parental leave": r"\bparental|\bmaternity|\bpaternity|\bparents?\b",
    "Meals": r"\bmeals?\b|\bfood\b|\blunch|\bsnacks?\b|\bcafeteria|\bcanteen|\bdinner",
    "Transport": r"\btransport|\bcabs?\b|\bshuttle|\bcommut|\bpick[\s-]?up",
    "Learning support": r"\btuition|\beducation|\blearning|\bcertification|\btraining|\bcourses?\b",
})  # fmt: skip
BRANCHES, BENEFITS = tuple(_BRANCH), tuple(_BENEFIT)
_STUDIES = re.compile(
    r"\beducation|\bqualif|\bstream|\bbranch|\bspeciali[sz]|\bdiscipline|\bstud", re.I
)

_HOURS = r"\d\s*(?:[ap]\.?m\b|:\d\d|hrs)"
_SHIFT = _words({
    "day": rf"\bshift|{_HOURS}",
    "evening": rf"\bevening|\bafternoon|(?:\bsecond|\b2nd) shift|{_HOURS}",
    "night": rf"\bnight|\bgraveyard|(?:\bthird|\b3rd) shift|{_HOURS}"
    r"|\b(?:us|uk|est|pst)\b.{0,20}\bshift|\bshift.{0,20}\b(?:us|est|pst)\b",
    "rotating": r"\brotat(?:ing|ional)|\bshifts?\b.{0,30}\brotat|\brotat.{0,20}\bshift"
    r"|24\s?(?:[x*/]|hours)\s?7",
})  # fmt: skip

_TRAVEL = re.compile(r"\btravel", re.I)
_NO_TRAVEL = re.compile(
    r"\btravel\b[^\n.]{0,25}?(?:\bnone\b|\bno\b|(?<!\d)0+\s?%(?!\s*(?:-|–|to))"
    r"|\bnot (?:req|exp|need))|\b(?:no|without|zero|(?<!\d)0+\s?%)\s+(?:\w+ )?travel",
    re.I,
)
_RELOCATION = re.compile(r"\brelocat", re.I)
_NO_RELOCATION = re.compile(
    r"\brelocation\b[^\n.]{0,40}?(?:\bno\b|\bnone\b|\bnot\b|\bn/a\b)|\bno relocation"
    r"|\b(?:not|cannot|unable)\b[^\n.]{0,40}\brelocation",
    re.I,
)
_WALK_IN = re.compile(
    r"\bwalk[\s-]?in (?:interview|drive|date|day|time|venue|address|selection)"
    r"|\b(?:interview|hiring|mode)\b[^\n.]{0,30}\bwalk[\s-]?in\b"
    r"|\b(?:can|may|direct(?:ly)?|please) walk[\s-]?in\b",
    re.I,
)
# The work of a recruiter, not an invitation to one.
_HOLDS_DRIVES = re.compile(
    r"\b(?:conduct|organi[sz]|assist|support|coordinat|manag|arrang|handl|plan|execut|schedul|run)\w*"
    r"\b[^\n.]{0,60}\bwalk[\s-]?in\b",
    re.I,
)
_WOMEN = re.compile(r"\bwom[ae]n\b|\bfemales?\b|\blad(?:y|ies)\b|\breturnship", re.I)
_GPA = re.compile(r"\bc?\.?g\.?p\.?a\b", re.I)
_NUMBER = re.compile(r"(?<![\d.])\d+(?:\.\d+)?")
_PERCENT = re.compile(r"(?<![\d.])(\d\d(?:\.\d+)?)\s*(?:%|per\s?cent)", re.I)
_YEAR = re.compile(r"(?<!\d)20[2-3]\d(?!\d)")
_YEAR_END = re.compile(r"(?<=20\d\d)\s?[/\-–]\s?(\d\d)(?!\d)")

_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
_DAY = r"(\d{1,2})(?:st|nd|rd|th)?"
_DATES = (  # the order of the groups: year, month, day
    (re.compile(r"(?<!\d)(20\d\d)-(\d\d)-(\d\d)(?!\d)"), (1, 2, 3)),
    (re.compile(rf"(?<!\d){_DAY}[\s\-]*(?:of )?([a-z]{{3,9}})\.?,?[\s\-]*(20\d\d)(?!\d)", re.I),
     (3, 2, 1)),
    (re.compile(rf"\b([a-z]{{3,9}})\.?\s+{_DAY},?\s+(20\d\d)(?!\d)", re.I), (3, 1, 2)),
)  # fmt: skip
_NUMERIC_DATE = re.compile(r"(?<!\d)(\d{1,2})[/.\-](\d{1,2})[/.\-](20\d\d)(?!\d)")


def checked(entry: Mapping[str, Any], lines: Sequence[str], employer: str = "") -> dict[str, Any]:
    """The facts of a reply that the posting backs, by column of `job_texts`. `lines` are its title
    and its blocks."""
    text = "\n".join(lines)
    degree, shift = _known(entry.get("degree"), _DEGREE), _known(entry.get("shift"), _SHIFT)
    # A subject counts beside a degree or a heading such as "Education", not anywhere.
    studies = [i for i, x in enumerate(lines) if _STUDIES.search(x) or _names_degree(x)]
    near = "\n".join(lines[i] for i in sorted({n for i in studies for n in (i, i + 1, i + 2)})
                     if i < len(lines))  # fmt: skip
    return {
        "degree": degree if degree and _DEGREE[degree].search(text) else None,
        "branches": _backed(entry.get("branches"), _BRANCH, near),
        "benefits": _backed(entry.get("benefits"), _BENEFIT, text),
        "shift": shift if shift and _on_shift(shift, text) else None,
        "travel": _yes_or_no(entry.get("travel"), _TRAVEL, _NO_TRAVEL, text),
        "relocation": _yes_or_no(entry.get("relocation"), _RELOCATION, _NO_RELOCATION, text),
        "cgpa_min": _cgpa(entry.get("cgpa"), lines),
        "marks_min": _marks(entry.get("marks"), text),
        "grad_years": _grad_years(entry.get("batch"), text),
        "walk_in": _walk_in(entry.get("walk_in_interview"), lines),
        "women": True if entry.get("for_women") is True and _WOMEN.search(text) else None,
        "closes_on": _closing(entry.get("apply_by"), text),
        "industry": _industry(entry.get("industry"), text, employer),
    }


_FROM_TO = re.compile(
    r"\b(\d{1,2})(?:[:.](\d\d))? ?([ap])\.?m\b\.?(?: ?\(?ist\)?)? ?(?:-|\u2013|to|till) ?"
    r"(\d{1,2})(?:[:.](\d\d))? ?([ap])\.?m\b",
    re.I,
)
_NAMED_SHIFT = re.compile(
    r"\b(?:evening|afternoon|night|graveyard|(?:second|2nd|third|3rd) shift|(?-i:US|UK))\b", re.I
)


def _on_shift(shift: str, text: str) -> bool:
    """Whether the words are there and, when only hours say it, whether they are such hours."""
    if not _SHIFT[shift].search(text):
        return False
    hours = set()
    for m in _FROM_TO.finditer(text):
        start, end = (
            int(h) % 12 * 60 + int(minute or 0) + 720 * (half in "pP")
            for h, minute, half in (m.group(1, 2, 3), m.group(4, 5, 6))
        )
        hours.add("night" if 0 < end < start else "day" if start < 720 else "evening")
    return shift == "rotating" or not hours or shift in hours or bool(_NAMED_SHIFT.search(text))


def _known(value: object, allowed: Iterable[str]) -> str | None:
    return value if isinstance(value, str) and value in allowed else None


def _industry(value: object, text: str, employer: str) -> str | None:
    """With the words that say so: the name alone would be a guess from the employer's."""
    quote = value.get("quote") if isinstance(value, dict) else None
    if not isinstance(value, dict) or not isinstance(quote, str):
        return None
    if re.search(r"\bclients?\b", quote, re.I):  # then it may be theirs
        return None
    words = re.findall(r"\w+", quote.casefold())
    said = " ".join(re.findall(r"\w+", text.casefold()))
    own = set(re.findall(r"\w+", employer.casefold()))
    known = sum(w not in own for w in words) >= 2 and f" {' '.join(words)} " in f" {said} "
    return _known(value.get("name"), INDUSTRIES) if known else None


def _walk_in(value: object, lines: Sequence[str]) -> bool | None:
    invited = any(_WALK_IN.search(x) and not _HOLDS_DRIVES.search(x) for x in lines)
    return True if value is True and invited else None


def _names_degree(line: str) -> bool:
    return any(p.search(line) for p in _DEGREE.values())


def _backed(
    given: object, patterns: Mapping[str, re.Pattern[str]], text: str
) -> tuple[str, ...] | None:
    named = {x for x in given if isinstance(x, str)} if isinstance(given, list) else set()
    return tuple(x for x, p in patterns.items() if x in named and p.search(text)) or None


def _yes_or_no(value: object, word: re.Pattern[str], no: re.Pattern[str], text: str) -> bool | None:
    """A "no" has to be written, and a "yes" is dropped where one is: the text says both."""
    value = {"yes": True, "no": False}.get(value, value) if isinstance(value, str) else value
    if not isinstance(value, bool) or not word.search(text):
        return None
    return value if value != bool(no.search(text)) else None


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return float(value)


def _cgpa(value: object, lines: Sequence[str]) -> float | None:
    """Out of ten: a GPA of 3.5 is on a scale of four."""
    number = _number(value)
    if number is None or not 5 <= number <= 10:
        return None
    for line, after in zip(lines, [*lines[1:], ""], strict=True):
        if _GPA.search(line) and number in {float(n) for n in _NUMBER.findall(f"{line} {after}")}:
            return number
    return None


def _marks(value: object, text: str) -> float | None:
    number = _number(value)
    said = {float(n) for n in _PERCENT.findall(text)}
    return number if number is not None and 35 <= number <= 95 and number in said else None


def _grad_years(value: object, text: str) -> tuple[int, ...] | None:
    """All of them or none: half a list would turn away the others."""
    given = {y for y in value if type(y) is int} if isinstance(value, list) else set()
    said = {int(y) for y in _YEAR.findall(text)} | {2000 + int(y) for y in _YEAR_END.findall(text)}
    if not given or not {min(given), max(given)} <= said or max(given) - min(given) > 6:
        return None
    return tuple(sorted(given))


def _closing(value: object, text: str) -> str | None:
    """A date that the text gives in a form with one reading; 07/01/2027 has two."""
    try:
        day = date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return day.isoformat() if day and day in _dates(text) else None


def _dates(text: str) -> set[date]:
    found: set[date] = set()

    def add(year: str, month: str | int, day: str) -> None:
        if isinstance(month, str) and not month.isdecimal():
            if month[:3].lower() not in _MONTHS:
                return
            month = _MONTHS.index(month[:3].lower()) + 1
        try:
            found.add(date(int(year), int(month), int(day)))
        except ValueError:  # no such day
            return

    for pattern, (year, month, day) in _DATES:
        for m in pattern.finditer(text):
            add(m[year], m[month], m[day])
    for m in _NUMERIC_DATE.finditer(text):
        a, b = int(m[1]), int(m[2])
        if a > 12 or a == b:
            add(m[3], b, m[1])
        elif b > 12:
            add(m[3], a, m[2])
    return found


# --- what a title says ----------------------------------------------------------------------------

LEVELS = (
    "Internship", "Entry level", "Senior", "Lead or principal", "Manager", "Vice president",
    "Director or above",
)  # fmt: skip
# "Executive Assistant to the Director" is no director.
_FOR_ANOTHER = re.compile(
    r"\b(?:assistant|secretary|associate|support|ea|pa) (?:to|for)\b|\boffice of\b", re.I
)
_VICE_PRESIDENT = re.compile(r"\b(?:[as]?vp|evp)\b|\bvice[\s-]*president", re.I)
_DIRECTOR = re.compile(
    r"\bdirector\b|\bhead\b(?!\s*(?:nurse|chef|cook|cashier|teller|waiter|house|count|constable|office))"
    r"|\bchief \w+(?: \w+)? officer\b|^\W*(?-i:C[EFTOI]O)\b|(?<!vice )(?<!vice-)\bpresident\b",
    re.I,
)
_MANAGER = re.compile(r"\b(?:manager|mgr)\b", re.I)
# They manage a thing or a client, not always people.
_OF_THINGS = re.compile(
    r"\b(?:products?|projects?|program(?:me)?s?|accounts?|relationships?|cases?|community|category"
    r"|property|brand|territory|portfolio|customer|client|success|engagement|partner(?:ship)?|campaign"
    r"|alliances?|channel|media|events?|content|release|test|contracts?|sales|wealth|configuration"
    r"|change|incident|problem|development|field|area|lease|data|service|delivery|collections?)"
    r"\s+(?:manager|mgr)\b",
    re.I,
)
_LEAD = re.compile(
    r"\blead\b(?!\s*(?:gen|time|qualif|manage|conver|nurtur|sourc|research|acqui|auditor))"
    r"|\bteam leader\b|\bprincipal\b(?!\s*(?:secretary|of school))"
    r"|\bstaff (?:\w+ ){0,2}(?:engineer|scientist|developer|designer|architect)\b",
    re.I,
)
_SENIOR = re.compile(r"\b(?:senior|snr|sr)\b(?!\s*(?:living|citizen|secondary|care|school))", re.I)
_ENTRY = re.compile(
    r"\b(?:junior|jr|trainee|apprentice|fresher|entry[\s-]level)s?\b"
    r"|\bgraduate (?:engineer|trainee|analyst|apprentice)",
    re.I,
)


def level_of(title: str, *, intern: bool) -> str | None:
    """How senior a job is, only where its title says so."""
    title = title.replace("_", " ")
    if intern:
        return "Internship"
    if _FOR_ANOTHER.search(title):
        return None
    entry = bool(_ENTRY.search(title))
    if _VICE_PRESIDENT.search(title):
        level = "Vice president"
    elif _DIRECTOR.search(title):
        level = "Director or above"
    elif _MANAGER.search(title) and not _OF_THINGS.search(title):
        level = "Manager"
    elif _LEAD.search(title):
        level = "Lead or principal"
    elif _SENIOR.search(title):
        level = "Senior"
    else:
        return "Entry level" if entry else None
    return None if entry else level  # "Trainee Manager" is not one yet
