"""The key points of a posting: the few short lines a reader sees before the full text.

The model writes them. Each must stand on a line of the posting: it may say less than that line, but
nothing else. The full text is kept, so a point that fails is dropped.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

LONGEST = 180
KNOWN_IN_LINE = 0.5  # the share of a point's words that one line of the posting must have
KNOWN = 0.75  # the share that the whole posting must have

_WORD = re.compile(r"[^\W_]+(?:\+\+|#)?")
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_FIRST = re.compile(r"(?:^|[.:;!?(]\s*)([^\W_]+)")
_MARKUP = re.compile(r"^\W*#|^[-*>•] |https?:|www\.|@|[<>`]|\]\(")
_PAIR = re.compile(r"([\w+#.]+),? or (?:an? )?([\w+#.]+)", re.I)
_OR = re.compile(r"\bor\b|/", re.I)
_PREFERRED = re.compile(
    r"\bprefer|\bdesir|\boptional|\b(?:a|an added) plus\b|\badvantage"
    r"|\b(?:nice|good)[\s-]to[\s-]have|\bbonus\b",
    re.I,
)
_DEGREE = re.compile(r"\bdegree|\bbachelor|\bmaster|\bdiploma|\bgraduat", re.I)
_ELSE = re.compile(r"\bor\b.*\b(?:related|equivalent|similar|relevant)\b", re.I)
_LIMITS = re.compile(
    r"\bnot?\b|\bnever\b|\bwithout\b|\bexcept\b|\bunless\b|\bonly\b|n['’]t\b|\brather than\b", re.I
)


@dataclass(frozen=True, slots=True)
class Line:
    text: str
    preferred: bool = False  # it stands among what is only preferred


def _roots(text: str) -> set[str]:
    """What its words begin with; of the short ones only numbers and names, such as "SQL"."""
    words = _WORD.findall(text)
    return {w.lower()[:5] for w in words if len(w) >= 4 or w[0].isdigit() or w[:2].isupper()}


def _numbers(text: str) -> set[str]:
    return {n.replace(",", "") for n in _NUMBER.findall(text)}


def _names(text: str) -> set[str]:
    """Words spelled like the name of a tool, product or place: "SQL", "S4", "Excel"."""
    first = set(_FIRST.findall(text))
    return {
        w
        for w in _WORD.findall(text)
        if w[0].isupper() and (sum(c.isupper() for c in w) > 1 or w not in first)
    }


def _closest(point: str, lines: Sequence[Line]) -> Line:
    roots = _roots(point)
    return max(lines, key=lambda x: (len(roots & _roots(x.text)), -len(x.text)))


def narrows(point: str, lines: Sequence[Line]) -> bool:
    """Whether a degree lost its "or related field", which lets more people apply."""
    asked = bool(_DEGREE.search(point)) and not _ELSE.search(point)
    return asked and bool(_ELSE.search(_closest(point, lines).text))


def _stands(point: str, lines: Sequence[Line], whole: str) -> bool:
    roots = _roots(point)
    if not roots or len(roots & _roots(whole)) < KNOWN * len(roots):
        return False
    if any(not re.search(rf"(?<!\w){re.escape(n)}(?!\w)", whole, re.I) for n in _names(point)):
        return False
    line = _closest(point, lines)
    if len(roots & _roots(line.text)) < KNOWN_IN_LINE * len(roots):
        return False
    if not _numbers(point) <= _numbers(line.text):  # years go with what they are asked for
        return False
    if (line.preferred or _PREFERRED.search(line.text)) and not _PREFERRED.search(point):
        return False
    if _LIMITS.search(line.text) and not _LIMITS.search(point):
        return False
    if narrows(point, lines):
        return False
    said = {w.lower() for w in _WORD.findall(point)}
    either = any({m[1].lower(), m[2].lower()} <= said for m in _PAIR.finditer(line.text))
    return not either or bool(_OR.search(point))  # "Java or Python" is not both


def key_points(given: object, lines: Sequence[Line], most: int) -> tuple[str, ...]:
    """The points of a reply that the posting's lines bear out, at most `most`."""
    whole = "\n".join(x.text for x in lines)
    kept: dict[str, str] = {}
    for raw in given if isinstance(given, list) and lines else ():
        point = " ".join(raw.split()).rstrip(" .;,") if isinstance(raw, str) else ""
        if point and _closest(point, lines).preferred and not _PREFERRED.search(point):
            point += " (preferred)"
        if 0 < len(point) <= LONGEST and not _MARKUP.search(point) and _stands(point, lines, whole):
            kept.setdefault(point.casefold(), point)
    return tuple(kept.values())[:most]
