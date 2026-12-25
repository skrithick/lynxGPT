"""What the model is told about a job's title, and the check that a title is that job's own."""

from __future__ import annotations

import re

LEVELS = (
    "Internship", "Entry level", "Senior", "Lead or principal", "Manager", "Vice president",
    "Director or above",
)  # fmt: skip
TITLE_RULE = """the title copied word for word, without these parts and no others: a city, \
state, country or region ("- India", "(AMER)", "Pan India"); an id or number code ("0412", \
"-2"); a pay grade ("T8", "(L5)"); years of experience, a shift, a date, "(m/f/d)", \
"(Contract)", "Urgent"; the branch, shop or company unit it is posted by ("Shared Services"); \
and, for bank staff only, the sales channel after the name ("Personal Banker-Inbound_Branch \
Banking-Service_0466" is "Personal Banker"). Everything else stays, whatever it stands behind: \
what the work is on, its field, department, product, technology, customers and seniority, as it \
tells one job from another. Most titles have nothing to leave out and are copied whole: \
"Architect, Data Platform", "Associate - Packing", "Assistant Manager - Payroll", "Business \
Analyst - Logistics", "Web Developer (PHP + Vue)", "Data Engineer - Pricing Solution", "Network \
Administrator (L2)", "Buyer, Brakes & Steering". Others lose only the end: "Staff Engineer, \
DevOps - India" is "Staff Engineer, DevOps", "Relationship Manager_Old Car Finance_Kanpur" is \
"Relationship Manager - Old Car Finance", "Java Developer_7-16years_Pan India" is "Java \
Developer", "Executive.Payroll.Shared Services - India" is "Executive - Payroll". Write a space \
for "_" and " - " for a dot or dash between two parts."""
LEVEL_RULE = """how senior the job is, read from the words of its title alone, never from \
what such a job is usually like. Go through this list and take the first that the title has a word \
for. Internship: intern. Director or above: director, head of, chief ... officer, president. Vice \
president: AVP, VP, SVP. Manager: manager, whatever stands before it ("Senior Manager", \
"Assistant Manager", "Senior Program Manager"). But a relationship, account, client, customer \
success or acquisition manager looks after customers: "Key Account Manager" is none, "Senior \
Relationship Manager" is Senior. Lead or principal: \
lead, team leader, principal, staff engineer, architect. Senior: senior, sr (also "Senior \
Associate", "Sr. Officer", "Senior Executive"). Entry level: junior, trainee, apprentice, \
fresher, graduate. none when the title has none of these words: Executive, Associate, \
Representative, Engineer II and L1 say nothing, nor does "Assistant to the Director"."""

# A level must have one of its words in the title: the model tends to take it from the years.
_WORDS_OF = {
    "Internship": r"intern(?:s|ship)?\b",
    "Entry level": r"(?:junior|jr|trainee|apprentice\w*|fresher\w*|graduate|entry)\b",
    "Senior": r"(?:senior|sr|snr)\b",
    "Lead or principal": r"(?:lead|leader|principal|staff|architect)\b",
    "Manager": r"(?:manager|mgr)\b",
    "Vice president": r"(?:[aes]?vp|vice)\b",
    "Director or above": r"(?:director|head|chief|president|c[a-z]o)\b",
}

_WORD = re.compile(r"[^\W_]+(?:\+\+|#)?")


def same_title(given: str, title: str) -> bool:
    """Whether a title the model gives is this one, perhaps shortened."""
    said, own = ({w.lower() for w in _WORD.findall(t)} for t in (given, title))
    # by the shorter one: a clean title is often a part of it
    return len(said & own) >= max(1, min(len(said), len(own)) / 2)


def cut_from(given: str, title: str) -> bool:
    """Whether a clean title has only words of the title it was made from."""
    said, own = ({w.lower() for w in _WORD.findall(t)} for t in (given, title))
    return bool(said) and said <= own


def level_said(level: object, title: str) -> str | None:
    """The level the model gives, if the title has a word for it."""
    word = _WORDS_OF.get(level) if isinstance(level, str) else None
    said = word and re.search(rf"\b{word}", title.replace("_", " "), re.I)
    return str(level) if said else None
