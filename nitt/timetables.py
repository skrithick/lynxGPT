"""Files of class timetables, one class after the other, made readable for a model.

A timetable names slots by letter, and a list below it says which course has which slot. Models get
that lookup wrong, so it is done here, and each class is put under a heading of its own. A day that
cannot be read with certainty is said to be unreadable rather than guessed.
"""

from __future__ import annotations

import re
from itertools import pairwise

_TITLE = re.compile(r"^.*\bTIME[ -]?TABLE\b.*$|^INSTITUTE SLOTS\b.*$", re.M)
_WEEKDAY = re.compile(r"^\W*(MON|TUES|WEDNES|THURS|FRI)DAY\b", re.I | re.M)
_LONGEST = 4_000  # characters of one timetable; what is longer goes on to something else

_COURSES = re.compile(r"^\W*(?:Course|S\. ?No|Sl\. ?No)", re.M)  # opens the list of courses
_CODE = re.compile(r"\b[A-Z]{4}\d\d\b")
_CREDITS = re.compile(
    r"(.*?)\s*\b\d\s+(?:([A-Z]\d?)\s+)?(?=[A-Z*])"
)  # title, credits, maybe a slot
_KIND = re.compile(r"\s*\((?:Theory|Lab)\)")
_PAUSE = re.compile(r"\b(?:LUNCH|BREAK|BREK)\b")
_SLOT = re.compile(r"[A-Z]\d?")
# What may follow the slots of a day: labs with their room and end.
_LAB = re.compile(r"[A-Z]{4}\d\d/?|/|[Ll]ab|at|till|\d+:\d\d|\(?LH\d+\)?")


def _courses(listed: str) -> tuple[dict[str, str], dict[str, str]]:
    """The titles by course code, and the codes by slot; a slot of two courses is left out."""
    titles: dict[str, str] = {}
    slots: dict[str, set[str]] = {}
    found = list(_CODE.finditer(listed))
    for at, end in pairwise([*(m.start() for m in found), len(listed)]):
        code = listed[at : at + 6]
        row = _CREDITS.match(" ".join(listed[at + 6 : end].split()))
        if row is None:
            continue
        # Some lists have the title before the code: "1. Fluid Mechanics CEPC12 3 C".
        before = listed[listed.rfind("\n", 0, at) + 1 : at].strip(" .0123456789")
        titles.setdefault(code, _KIND.sub("", row[1] or before).strip())
        if row[2]:
            slots.setdefault(row[2], set()).add(code)
    return titles, {slot: codes.pop() for slot, codes in slots.items() if len(codes) == 1}


def _day(cells: str, titles: dict[str, str], slots: dict[str, str]) -> str | None:
    """The courses of a day in their order; None if any part of the row is not understood."""
    classes: list[str] = []
    labs: list[str] = []
    for cell in _PAUSE.sub(" ", cells).split():
        if _SLOT.fullmatch(cell) and cell in slots and not labs:
            code = slots[cell]
            classes.append(f"{code} {titles[code]}")  # no slot: models sort by it
        elif _LAB.fullmatch(cell):
            code = cell.rstrip("/")
            labs.append(f"{cell} {titles[code]}" if titles.get(code) else cell)
        else:
            return None
    return "; ".join([*classes, *([" ".join(labs)] if labs else [])]) or None


def _by_day(table: str) -> str:
    """A paragraph for each weekday, or nothing where the list of courses gives no slots. Each names
    the class: of five lines that look alike, models copied the one of the day before."""
    title = table.partition("\n")[0]
    name = re.split(r"TIME[ -]?TABLE", title)[-1].strip(" /:,\u2013-")
    days = list(_WEEKDAY.finditer(table))[:5]
    courses = _COURSES.search(table, days[-1].end())
    if courses is None:
        return ""
    titles, slots = _courses(table[courses.start() :])
    if not slots:
        return ""
    lines = []
    ends = [*(day.start() for day in days[1:]), courses.start()]
    for day, end in zip(days, ends, strict=True):
        read = _day(table[day.end() : end], titles, slots)
        read = read or "not readable, see the document itself"
        lines.append(f"Classes on {day[1].title()}day, {name}: {read}")
    return "\n\n".join(lines) + "\n\n"


def spell_out(text: str) -> str:
    """The text with each class's timetable under a heading, and its courses given by day. So a
    class also gets chunks of its own: cut by size, its days end up beside the next class's list."""
    bounds = [*(m.start() for m in _TITLE.finditer(text)), len(text)]
    tables = [
        (start, end)
        for start, end in pairwise(bounds)
        if len(_WEEKDAY.findall(text, start, end)) >= 5
    ]
    if any(end - start > _LONGEST for start, end in tables):
        return text
    for start, end in reversed(tables):
        table = text[start:end].lstrip()
        title, _, rest = table.partition("\n")
        text = f"{text[:start]}\n## {title.strip()}\n{_by_day(table)}{rest}{text[end:]}"
    return text
