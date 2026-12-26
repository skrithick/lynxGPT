"""Digests and inboxes of records that are searched in a local index (`search.local`)."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from lynxlib.alerts.saved import parse_filters
from lynxlib.core.errors import ServiceUnavailable, ValidationFailed
from lynxlib.documents.text import fold
from lynxlib.search.local import LocalIndex, View, allowed, cards, read_meta


@dataclass(frozen=True)
class LocalMatcher:
    """A `digest.Matcher` over a local index. A match is a card, so the template of a digest gets
    what a search shows.

    A result is new when its `LocalDoc.ready` is. A saved search whose filters limit nothing, such
    as "on sale: false" where that means either, finds nothing. The index has to be kept fresh
    where the digests run, for instance by `local_sync.serve_local`.
    """

    index: LocalIndex

    def condition(
        self, filters: Mapping[str, Any], words: Sequence[str]
    ) -> tuple[dict[str, Any], list[str]]:
        parsed = parse_filters(self.index.st.filters, filters)
        if not parsed and not words:
            raise ValidationFailed("no filter and no title word")
        if set(filters) - set(parsed) - {"include_inactive"}:  # it no longer says anything
            raise ValidationFailed("a stored filter has no value any more")
        return parsed, [fold(w) for w in words]

    async def find(
        self,
        conditions: Sequence[tuple[dict[str, Any], list[str]]],
        start: datetime,
        end: datetime,
        limit: int,
    ) -> tuple[list[dict[str, Any]], int]:
        return await asyncio.to_thread(self._find, conditions, start, end, limit)

    def _find(
        self,
        conditions: Sequence[tuple[dict[str, Any], list[str]]],
        start: datetime,
        end: datetime,
        limit: int,
    ) -> tuple[list[dict[str, Any]], int]:
        with self.index.use() as view:
            _check_synced(view, end)
            rows = view.con.execute(
                "SELECT id, title FROM docs WHERE active AND ready > ? AND ready <= ?"
                " ORDER BY title, id",
                (int(start.timestamp()), int(end.timestamp())),
            ).fetchall()
            found: set[int] = set()
            for filters, words in conditions:
                left = _left(view, filters, words)
                found |= {
                    doc
                    for doc, title in rows
                    if left & view.index.bit(doc) and (not words or _names(title, words))
                }
            matches = [doc for doc, _ in rows if doc in found]
            return cards(view.con, matches[:limit]), len(matches)

    async def newest(
        self,
        searches: Sequence[tuple[tuple[dict[str, Any], list[str]], datetime]],
        end: datetime,
        limit: int,
    ) -> list[tuple[datetime, dict[str, Any]]]:
        """The last records that became ready up to `end` and meet a condition, each with when
        it did, newest first. A condition finds only what became ready after its own time."""
        return await asyncio.to_thread(self._newest, searches, end, limit)

    def _newest(
        self,
        searches: Sequence[tuple[tuple[dict[str, Any], list[str]], datetime]],
        end: datetime,
        limit: int,
    ) -> list[tuple[datetime, dict[str, Any]]]:
        with self.index.use() as view:
            _check_synced(view, end)
            ids = view.index.ids
            # Sets of numbers, and a title folded once: this runs often, over a month of records.
            wanted = [
                (
                    frozenset(map(ids.__getitem__, view.index.positions(left))),
                    words,
                    int(start.timestamp()),
                )
                for (filters, words), start in searches
                if (left := _left(view, filters, words))
            ]
            rows = view.con.execute(
                "SELECT id, title, ready FROM docs WHERE active AND ready > ? AND ready <= ?"
                " ORDER BY ready DESC, id DESC",
                (min((start for *_, start in wanted), default=0), int(end.timestamp())),
            )
            found: list[tuple[datetime, dict[str, Any]]] = []
            for doc, title, ready in rows:
                if len(found) == limit:
                    break
                asked = [words for left, words, start in wanted if ready > start and doc in left]
                if not asked:
                    continue
                folded = fold(title)
                if any(not words or any(w in folded for w in words) for words in asked):
                    at = datetime.fromtimestamp(ready, UTC)
                    found += [(at, card) for card in cards(view.con, [doc])]
            return found


def _check_synced(view: View, end: datetime) -> None:
    synced = read_meta(view.con).get("synced_at")
    if synced is None or datetime.fromisoformat(synced) < end:
        # The window would move past records that the index does not hold yet.
        raise ServiceUnavailable("the search index is behind; try again later")


def _left(view: View, filters: dict[str, Any], words: list[str]) -> int:
    """The docs that pass every filter: none if nothing is asked, which would match them all."""
    limits = allowed(view, filters).values()
    if not limits and not words:
        return 0
    left = view.index.live
    for allowed_by in limits:
        left &= allowed_by
    return left


def _names(title: str, words: list[str]) -> bool:
    title = fold(title)
    return any(w in title for w in words)
