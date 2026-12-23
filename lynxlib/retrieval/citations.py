"""Numbered passages for the model, and the sources its answer cites.

The chunks of one item form one passage, so that [n] in the answer and entry n of the sources
name the same thing.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise

from lynxlib.retrieval.corpus import Hit

# [3] or [1, 3]; not a Markdown link like [3](url).
CITATION = re.compile(r"\[(\d+(?:\s*,\s*\d+)*)\](?!\()")


@dataclass(frozen=True)
class Citation:
    """An item an answer was taken from; `source` is its name in the corpus."""

    source: str
    title: str
    url: str | None


def group_by_source(hits: Sequence[Hit]) -> list[list[Hit]]:
    """The hits of each item together, items and hits both staying in best-first order."""
    groups: dict[tuple[str, int], list[Hit]] = {}
    for hit in hits:
        groups.setdefault((hit.source, hit.item_id), []).append(hit)
    return list(groups.values())


def _passage(group: Sequence[Hit]) -> str:
    """One item's chunks, without the title and heading lines they repeat."""
    opening = group[0].text.split("\n")[0]
    parts = [group[0].text]
    for previous, hit in pairwise(group):
        lines = hit.text.split("\n")
        heading_gone = False
        if lines[0] == opening:
            del lines[0]
            # With no title, that opening line was the heading line itself.
            heading_gone = not hit.title and opening == hit.headings
        same_heading = hit.headings and hit.headings == previous.headings
        if same_heading and not heading_gone and lines[:1] == [hit.headings]:
            del lines[0]
        if lines:
            parts.append("\n".join(lines))
    return "\n".join(parts)


def build_context(groups: Sequence[Sequence[Hit]]) -> str:
    return "\n\n".join(f"[{i}] {_passage(group)}" for i, group in enumerate(groups, start=1))


def keep_cited(answer: str, sources: Sequence[Citation]) -> tuple[str, list[Citation]]:
    """Keep only the sources the answer cites, renumbered 1..n in order of first citation so
    [n] still matches the list. Brackets naming a number that isn't a source are left alone."""
    order: dict[int, int] = {}  # old number -> new number

    def renumber(match: re.Match[str]) -> str:
        numbers = [int(n) for n in match.group(1).split(",")]
        if not all(1 <= n <= len(sources) for n in numbers):
            return match.group(0)
        return "".join(f"[{order.setdefault(n, len(order) + 1)}]" for n in dict.fromkeys(numbers))

    answer = CITATION.sub(renumber, answer)
    return answer, [sources[n - 1] for n in order]
