"""How much experience a job asks for, read from its words, and whether a fresher could apply.

Ported from lynx, where it was measured against the sites' own labels. Missing a fresher job is the
mistake that matters: a job counts as experienced only when it clearly asks for 3+ years.
"""

from __future__ import annotations

import re

from lynxlib.documents.text import squash

_TAG = re.compile(r"<[^>]+>")
# Words that make a role a fresher one wherever they appear in a title or a site's level.
_FRESHER = re.compile(
    r"\b(?:interns?|internships?|trainees?|apprentices?|apprenticeships?|freshers?|junior|jr|"
    r"entry[\s-]*level|early[\s-]*(?:in[\s-]*)?career|co[\s-]?ops?|summer[\s-]*analysts?|"
    r"(?:new|recent)[\s-]*(?:college[\s-]*|university[\s-]*)?grad(?:uate)?s?|"
    r"campus[\s-]*(?:hires?|hiring|recruits?)|university[\s-]*(?:hires?|graduates?))\b",
    re.I,
)
# Words that usually mean the same, unless the title also has a senior word.
_FRESHER_WEAK = re.compile(r"\b(?:graduates?|grads?|campus|university|students?|college)\b", re.I)
_LEVEL_FRESHER = re.compile(r"\bentry\b", re.I)  # a site's own label: "Entry", "Entry Level Talent"
# People who run these programmes, not people on them: "Campus Recruiter", "Internship Lead".
_PROGRAMME_STAFF = re.compile(
    r"\b(?:intern(?:ship)?s?|campus|university|graduate|early[\s-]*career)\s+"
    r"(?:programs?|programmes?|recruit\w*|relations|hiring|talent|coordinator|manager|lead|"
    r"director|partner|specialist|acquisition)\b",
    re.I,
)
# Never a fresher role, so not worth a request to read.
_ALWAYS_SENIOR = re.compile(
    r"\b(?:principal|director|head|vp|svp|avp|vice[\s-]*president|president|chief|cto|ceo|cfo|coo|cio|"
    r"distinguished|gm|agm|dgm|hod)\b",
    re.I,
)
# Probably experienced, but the job's text decides. With no text to say so, they go.
_SENIOR_TITLE = re.compile(
    r"\b(?:senior|snr|sr|lead(?!\s*gen)|leader|staff(?!\s*nurse)|manager|mgr|architect|in[\s-]*charge|"
    r"iii|iv|sde[\s-]*[3-9]|"
    r"(?:engineer|analyst|developer|scientist|specialist|consultant)\s*[-,]?\s*[3-9])\b",
    re.I,
)
_SENIOR_LEVEL = re.compile(
    r"\b(?:experienced|professional|mid(?:[\s/-]*(?:level|senior))?|senior|manager|director|"
    r"vice[\s-]*president|executive|cxo|team[\s-]*lead)\b",
    re.I,
)
_FRESHER_TEXT = re.compile(
    r"\b(?:freshers?|fresh[\s-]*graduates?|(?:new|recent)[\s-]*(?:college[\s-]*)?graduates?|"
    r"entry[\s-]*level\s+(?:position|role|job|opportunit\w+)|no\s+(?:prior\s+|previous\s+)?experience|"
    r"currently\s+enrolled|final[\s-]*year\s+students?|pursuing\s+(?:an?\s+|your\s+)?"
    r"(?:bachelor|master|degree|phd|b\s?tech|m\s?tech|graduation))\b",
    re.I,
)

_NUMBER = r"\d+(?:\.\d+)?|one|two|three|four|five|six|seven|eight|nine|ten"
_WORDS = {
    w: i
    for i, w in enumerate(
        ["one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"], 1
    )
}
_YEARS = re.compile(
    rf"(?:\b({_NUMBER})\s*(?:-|–|—|to)\s*)?\b({_NUMBER})\s*\+?\s*(?:years?|yrs?)(?:\(s\))?\b",
    re.I,
)
# A figure counts as experience asked for unless it is clearly about something else. Requiring
# a word like "experience" nearby missed real requirements: "5+ years in device modeling".
_NOT_ASKED_BEFORE = re.compile(
    r"(?:\bpast|\blast|\bnext|\bwithin|\bevery|\bsince|\bfirst|\bafter|\bfor\s+over|\bover\s+the|"
    r"\bfor\s+more\s+than|\bfor\s+nearly|\bgap\s+of|\bbond\s+of|\bterm\s+of|\bwe\W?re)\s*$",
    re.I,
)
# "4 years of college", "15 years full time education", "18 years old", "a 2 year contract"
_NOT_ASKED_AFTER = re.compile(
    r"^\s*(?:of\s+)?(?:full[\s-]*time\s+)?(?:formal\s+)?(?:education|degree|course|programs?|old|ago|"
    r"of\s+age|study|schooling|college|university|bachelor|contract|bond|warranty|term|in\s+a\s+row|"
    r"history|legacy|heritage|innovation|excellence|service|success|growth|leadership|partnership|"
    r"delivering|serving|transforming|building|trust)",
    re.I,
)
# A figure after "or" is another route into the job, rather than a further requirement.
_AN_ALTERNATIVE = re.compile(r"\bor\b[^.;]{0,120}$", re.I)
# "A bachelor's and 4+ years, or a PhD and 2+": the PhD route doesn't make it a fresher job.
_DOCTORATE_ROUTE = re.compile(r"\b(?:ph\.?\s?d|doctor\w*)\b[^.;]{0,130}$", re.I)
_NICE_TO_HAVE = re.compile(
    r"preferred|desirable|ideally|nice[\s-]*to[\s-]*have|good[\s-]*to[\s-]*have|\ba\s+plus\b|bonus",
    re.I,
)
_PREFERRED_SECTION = re.compile(
    r"(?:preferred|desired)\s+(?:qualifications?|skills?|experience|requirements?)\b.*?"
    r"(?=(?:minimum|basic|required)\s+(?:qualifications?|requirements?)|\Z)",
    re.I | re.S,
)
# The filter's two guesses: nothing rules these jobs out, but nothing shows they suit freshers.
NOTHING_AGAINST = "text states no experience"
NO_TEXT = "no text to read, and the title has nothing against it"
# Above this a figure is about the company ("over 25 years of experience in the industry").
_MOST_YEARS_ASKED = 20.0


def _number(text: str) -> float:
    return float(_WORDS.get(text.lower()) or text)


def _strongest(plain: str, *, count_nice_to_have: bool) -> tuple[float, float | None, str] | None:
    best: tuple[float, float | None, str] | None = None
    alternative: tuple[float, float | None, str] | None = None
    doctorate: tuple[float, float | None, str] | None = None
    for m in _YEARS.finditer(plain):
        before = plain[max(0, m.start() - 40) : m.start()]
        # only this sentence: the next may start "Nice to have"
        same_sentence = plain[m.end() : m.end() + 40].partition(".")[0]
        if not count_nice_to_have and _NICE_TO_HAVE.search(before + same_sentence):
            continue
        if _NOT_ASKED_BEFORE.search(plain[max(0, m.start() - 20) : m.start()]):
            continue
        if _NOT_ASKED_AFTER.match(plain[m.end() :]):
            continue
        low = _number(m[1] or m[2])
        if low >= _MOST_YEARS_ASKED:
            continue
        quote = squash(plain[max(0, m.start() - 70) : m.end() + 50])
        found = (low, _number(m[2]) if m[1] else None, quote)  # "0 to 2+" tops out around two
        leading_up = plain[max(0, m.start() - 150) : m.start()]
        if _DOCTORATE_ROUTE.search(leading_up):
            doctorate = doctorate or found
        elif _AN_ALTERNATIVE.search(leading_up):
            alternative = alternative if alternative and alternative[0] <= low else found
        elif best is None or low > best[0]:
            best = found
    # "3+ years, OR a bachelor's and 1+ year": any route open to a graduate keeps the job
    if best and alternative:
        return min(best, alternative, key=lambda found: found[0])
    return best or alternative or doctorate


def _requirement(text: str | None) -> tuple[float, float | None, str] | None:
    """The highest experience a text asks for, as (at least, at most, the words that say so)."""
    if not text:
        return None
    plain = _TAG.sub(" ", text)
    asked = _strongest(_PREFERRED_SECTION.sub(" ", plain), count_nice_to_have=False)
    # a job whose only figure is "Preferred Qualifications: 7+ years" still isn't for a fresher
    return asked or _strongest(plain, count_nice_to_have=True)


def required_years(text: str | None) -> tuple[float, float | None] | None:
    """The experience a text asks for as (at least, at most).

    The highest figure wins when skills stack ("5+ years of Java, 2+ years of Python"), and the
    lowest when they're alternatives ("3+ years, or a bachelor's and 1+ year"), so no route for a
    graduate is missed. A PhD route only counts if the text offers no other.
    """
    found = _requirement(text)
    return found[:2] if found else None


_LABELLED = re.compile(
    r"^\W*(?:(?:total|overall|relevant|work|required|minimum) )?experience(?: required| range)?"
    r"\s*[:–-]\s*(\d{1,2})\s*(?:-|–|to)\s*(\d{1,2})\s*\+?\s*(?:years?|yrs?)\b"
    r"(?=\s*(?:$|[.,;|)•]|(?-i:[A-Z])[\w ]{2,25}:"
    r"|of (?:(?:total|overall|relevant|professional|work) )*experience\b))",
    re.I | re.M,
)
_ANY_RANGE = re.compile(r"(\d{1,2})\s*\+?\s*(?:-|–|to)\s*(\d{1,2})\s*\+?\s*(?:years?|yrs?)\b", re.I)
_ANY_LEAST = re.compile(
    r"\b(?:minimum|at least|min\.?)\s*(?:of\s*)?(\d{1,2}(?:\.\d)?)\s*\+?\s*(?:years?|yrs?)\b", re.I
)


def labelled_years(text: str) -> tuple[float, float] | None:
    """What a line such as "Experience: 4-5 years" says, unless the text also says otherwise."""
    found = {(float(a), float(b)) for a, b in _LABELLED.findall(text)}
    if len(found) != 1:
        return None
    ((least, most),) = found
    ranges = {(float(a), float(b)) for a, b in _ANY_RANGE.findall(text)}
    others = {float(n) for n in _ANY_LEAST.findall(text)}
    clear = least < most <= 40 and ranges <= found and others <= {least}
    return (least, most) if clear else None


def what_it_asks(text: str | None) -> str | None:
    """The words in a job's text that state the experience it asks for, to check a decision by."""
    found = _requirement(text)
    return found[2] if found else None


def _fits(years: tuple[float, float | None]) -> bool:
    return years[0] <= 2  # "2-5 years" stays: it starts at the edge of what the user asked for


def _show(years: tuple[float, float | None]) -> str:
    low, high = years
    return f"{low:g}-{high:g} years" if high is not None else f"{low:g}+ years"


def _from_listing(title: str, level: str) -> tuple[bool, str] | None:
    """What the title and the site's own level settle alone, and why; None if it takes the text."""
    title = title.replace("_", " ")  # "2027 Campus Hire_Engineer_SW"
    role = _PROGRAMME_STAFF.sub(" ", title)
    if m := _FRESHER.search(role):
        return True, f'title says "{m[0]}"'
    if m := _FRESHER.search(level) or _LEVEL_FRESHER.search(level):
        return True, f'site\'s level says "{m[0]}"'
    if years := required_years(level):
        return _fits(years), f"site's level asks {_show(years)}"
    if m := _ALWAYS_SENIOR.search(title):
        return False, f'title says "{m[0]}"'
    if _seniority_hint(title, level) is None and (
        m := _FRESHER_WEAK.search(role) or _FRESHER_WEAK.search(level)
    ):
        return True, f'title says "{m[0]}"'
    return None


def _seniority_hint(title: str, level: str) -> str | None:
    """Why a job sounds experienced, which only counts if its text doesn't say otherwise."""
    title = title.replace("_", " ")
    if m := _SENIOR_LEVEL.search(level):
        return f'site\'s level says "{m[0]}"'
    if m := _SENIOR_TITLE.search(title):
        return f'title says "{m[0]}"'
    return "title is someone who runs the programme" if _PROGRAMME_STAFF.search(title) else None


def explain(
    title: str,
    description: str | None = None,
    experience_level: str | None = None,
    job_type: str | None = None,
) -> tuple[bool, str]:
    """Whether a fresher could apply (an intern or new graduate role, or 0-2 years), and why."""
    level = " ".join(x for x in (experience_level, job_type) if x)
    if (verdict := _from_listing(title, level)) is not None:
        return verdict
    if years := required_years(description):
        return _fits(years), f"text asks {_show(years)}"
    text = description or ""
    if m := _FRESHER_TEXT.search(text):
        return True, f'text says "{m[0]}"'
    if hint := _seniority_hint(title, level):
        return False, hint
    return True, NOTHING_AGAINST if text else NO_TEXT


def is_fresher_role(
    title: str,
    description: str | None = None,
    experience_level: str | None = None,
    job_type: str | None = None,
) -> bool:
    return explain(title, description, experience_level, job_type)[0]
