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
        # Titles are stored with their whitespace collapsed, maybe after a prefix of the app's. An
        # item with none opens its chunks with a heading or with body text, and only a heading
        # may be dropped.
        title = " ".join((hit.title or "").split())
        if title and lines[0] == opening and opening.endswith(title):
            del lines[0]
        if hit.headings and hit.headings == previous.headings and lines[:1] == [hit.headings]:
            del lines[0]
        if lines:
            parts.append("\n".join(lines))
    return "\n".join(parts)


def build_context(groups: Sequence[Sequence[Hit]]) -> str:
    return "\n\n".join(f"[{i}] {_passage(group)}" for i, group in enumerate(groups, start=1))


def _numbers(citation: re.Match[str]) -> list[int]:
    return [int(n) for n in citation.group(1).split(",")]


def cites_unknown(answer: str, passages: int) -> bool:
    """Whether a bracketed number in `answer` is none of the passages 1..`passages`."""
    return any(not 1 <= n <= passages for m in CITATION.finditer(answer) for n in _numbers(m))


def keep_cited(answer: str, sources: Sequence[Citation]) -> tuple[str, list[Citation]]:
    """Keep only the sources the answer cites, renumbered 1..n in order of first citation so
    [n] still matches the list. A number that isn't a source is dropped from a group that has
    one that is; a bracket with none, such as [2024], stays as written."""
    order: dict[int, int] = {}  # old number -> new number

    def renumber(match: re.Match[str]) -> str:
        known = [n for n in dict.fromkeys(_numbers(match)) if 1 <= n <= len(sources)]
        if not known:
            return match.group(0)
        return "".join(f"[{order.setdefault(n, len(order) + 1)}]" for n in known)

    answer = CITATION.sub(renumber, answer)
    return answer, [sources[n - 1] for n in order]
