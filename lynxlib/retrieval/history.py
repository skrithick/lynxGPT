"""What of a conversation a follow-up needs.

Only the last few turns are used, with answers cut short, so a follow-up costs a few hundred
extra tokens and a first question costs nothing extra. What lies further back can be given as a
summary.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from lynxlib.retrieval.citations import CITATION

HISTORY_TURNS = 3
HISTORY_ANSWER_CHARS = 300

# A question needs the conversation to make sense if it points back ("them", "that one", "what
# about PG?") or is too short to stand alone ("Saturday?").
_REFERS_BACK = re.compile(
    r"\b(it|its|they|them|their|theirs|that|those|this|these|there|then|he|she|him|her|same|above|"
    r"previous|earlier|former|latter|else|another|other|ones?|more)\b"
    r"|^\s*(and|also|but|so|what about|how about)\b",
    re.I,
)
# "When are my exams?" makes sense alone, but whose they are may have been said before.
_PERSONAL = re.compile(r"\b(i|i'm|im|me|my|mine|we|us|our)\b", re.I)


@dataclass(frozen=True)
class Turn:
    """One earlier question of a conversation and what was answered."""

    question: str
    answer: str = ""


def compact_history(
    history: Sequence[Turn],
    *,
    turns: int = HISTORY_TURNS,
    answer_chars: int = HISTORY_ANSWER_CHARS,
    summary: str = "",
) -> str:
    """The last turns as "Q: ... / A: ..." lines, answers truncated and citation marks dropped
    (they number the old passages, not the new ones), after the `summary` of those before."""
    lines = [f"Summary of what came before: {' '.join(summary.split())}"] if summary.strip() else []
    for turn in history[-turns:] if turns else ():
        answer = " ".join(CITATION.sub("", turn.answer).split())
        if len(answer) > answer_chars:
            answer = answer[:answer_chars].rsplit(" ", 1)[0] + "…"
        lines += [f"Q: {' '.join(turn.question.split())}", f"A: {answer}"]
    return "\n".join(lines)


def needs_rewrite(question: str, *, personal: bool = False) -> bool:
    """Whether a search for `question` needs the conversation; with `personal`, also where it
    speaks of the one who asks."""
    return (
        len(question.split()) <= 4
        or bool(_REFERS_BACK.search(question))
        or (personal and bool(_PERSONAL.search(question)))
    )


def tells_of_self(history: Sequence[Turn], summary: str = "") -> bool:
    """Whether the one who asks may have said who they are, which can decide what any later
    question is about, whatever its words."""
    return bool(summary.strip()) or any(_PERSONAL.search(turn.question) for turn in history)
