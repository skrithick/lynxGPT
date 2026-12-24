"""Words as the local index compares them, and what an app says about its own.

A `Vocabulary` holds the words that are particular to a subject: names written in several ways,
phrases that mean the same, and phrases that set a filter rather than search the text.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any

from lynxlib.documents.text import fold

TOKEN = re.compile(r"[^\W_]+")

Phrase = tuple[str, ...]


@dataclass(frozen=True)
class Vocabulary:
    """The words of one subject. Phrases are written as people write them.

    `joined` makes one word of names that hold punctuation or are written both apart and
    together. Each is a literal the name can't do without, a pattern and the word: looking for the
    literal first makes a long text 20 times faster. The pattern is matched in lower case without
    accents.
    `stop` are words of a query that say nothing. `synonyms` are groups of phrases that mean the
    same; each finds the others.
    `meant` are phrases of a query that set a filter: the filter's name and its value, one of the
    values if the filter takes a list. `unless` names, for the first word of such a phrase, the
    words after it that make it text again ("remote control").
    `numbers` are patterns whose first group is the value of a filter ("5 years").
    """

    joined: tuple[tuple[str, str, str], ...] = ()
    stop: frozenset[str] = frozenset()
    synonyms: tuple[tuple[str, ...], ...] = ()
    meant: Mapping[str, tuple[str, Any]] = field(default_factory=dict)
    unless: Mapping[str, frozenset[str]] = field(default_factory=dict)
    numbers: tuple[tuple[re.Pattern[str], str], ...] = ()

    @cached_property
    def _joined(self) -> list[tuple[str, re.Pattern[str], str]]:
        return [(literal, re.compile(p), f" {word} ") for literal, p, word in self.joined]

    @cached_property
    def groups(self) -> dict[Phrase, tuple[Phrase, ...]]:
        """Every phrase that has synonyms, with its whole group."""
        out: dict[Phrase, tuple[Phrase, ...]] = {}
        for phrases in self.synonyms:
            group = tuple(dict.fromkeys(tuple(self.tokens(p)) for p in phrases))
            out.update(dict.fromkeys(group, group))
        return out

    @cached_property
    def longest(self) -> int:
        """The words in the longest phrase that has synonyms."""
        return max(map(len, self.groups), default=1)

    @cached_property
    def meanings(self) -> dict[Phrase, tuple[str, Any]]:
        """`meant`, by the words of the phrase."""
        return {tuple(self.tokens(phrase)): meant for phrase, meant in self.meant.items()}

    @cached_property
    def special(self) -> frozenset[str]:
        """The words of `synonyms` and `meant`, which are never taken for a slip."""
        return frozenset(w for phrase in (*self.groups, *self.meanings) for w in phrase)

    def tokens(self, text: str | None) -> list[str]:
        """The words of a text in lower case without accents, each `joined` name as one word."""
        if not text:
            return []
        words = fold(text)
        for literal, pattern, word in self._joined:
            if literal in words:
                words = pattern.sub(word, words)
        return TOKEN.findall(words)

    def key(self, name: str) -> str:
        """A name as one word: "Power BI" and "PowerBI" are the same."""
        return "".join(self.tokens(name))

    def phrases(self, names: Iterable[str]) -> dict[Phrase, str]:
        """Names of up to three words by their words, for `find`."""
        return {tuple(self.tokens(name)): name for name in names}

    def find(self, text: str, known: Mapping[Phrase, str], most: int = 12) -> list[str]:
        """The names of `known` (see `phrases`) that a text holds, in order, without repeats."""
        words = self.tokens(text)
        found: dict[str, None] = {}
        for i in range(len(words)):
            for size in (3, 2, 1):
                if name := known.get(tuple(words[i : i + size])):
                    found[name] = None
                    break
            if len(found) >= most:
                break
        return list(found)


# --- spelling -------------------------------------------------------------------------------------

_LETTERS = "abcdefghijklmnopqrstuvwxyz"


def one_edit(word: str) -> set[str]:
    """Every word one slip away: a letter left out, added, changed or swapped with the next."""
    splits = [(word[:i], word[i:]) for i in range(len(word) + 1)]
    out = {a + b[1:] for a, b in splits if b}
    out |= {a + b[1] + b[0] + b[2:] for a, b in splits if len(b) > 1}
    out |= {a + c + b[1:] for a, b in splits if b for c in _LETTERS}
    return out | {a + c + b for a, b in splits for c in _LETTERS}


def distance(a: str, b: str) -> int:
    """Edits between two words, a swap of neighbours counting as one."""
    before: list[int] = []
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        before, last, row = row, before, [i]
        for j, y in enumerate(b, 1):
            cost = min(before[j] + 1, row[j - 1] + 1, before[j - 1] + (x != y))
            if i > 1 and j > 1 and x == b[j - 2] and a[i - 2] == y:
                cost = min(cost, last[j - 2] + 1)
            row.append(cost)
    return row[-1]
