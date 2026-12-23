"""What of a conversation a follow-up needs.

Only the last few turns are used, with answers cut short, so a follow-up costs a few hundred
extra tokens and a first question costs nothing extra.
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


@dataclass(frozen=True)
class Turn:
    """One earlier question of a conversation and what was answered."""

    question: str
    answer: str = ""


def compact_history(history: Sequence[Turn]) -> str:
    """The last turns as "Q: ... / A: ..." lines, answers truncated and citation marks dropped
    (they number the old passages, not the new ones)."""
    lines: list[str] = []
    for turn in history[-HISTORY_TURNS:]:
        answer = " ".join(CITATION.sub("", turn.answer).split())
        if len(answer) > HISTORY_ANSWER_CHARS:
            answer = answer[:HISTORY_ANSWER_CHARS].rsplit(" ", 1)[0] + "…"
        lines += [f"Q: {' '.join(turn.question.split())}", f"A: {answer}"]
    return "\n".join(lines)


def needs_rewrite(question: str) -> bool:
    return len(question.split()) <= 4 or bool(_REFERS_BACK.search(question))
