"""Digests of records that are searched in a local index (`search.local`)."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from lynxlib.alerts.saved import parse_filters
from lynxlib.core.errors import ServiceUnavailable, ValidationFailed
from lynxlib.documents.text import fold
from lynxlib.search.local import LocalIndex, allowed, cards, read_meta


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
            synced = read_meta(view.con).get("synced_at")
            if synced is None or datetime.fromisoformat(synced) < end:
                # The window would move past records that the index does not hold yet.
                raise ServiceUnavailable("the search index is behind; try again later")
            rows = view.con.execute(
                "SELECT id, title FROM docs WHERE active AND ready > ? AND ready <= ?"
                " ORDER BY title, id",
                (int(start.timestamp()), int(end.timestamp())),
            ).fetchall()
            found: set[int] = set()
            for filters, words in conditions:
                limits = allowed(view, filters).values()
                if not limits and not words:  # it would match every record
                    continue
                left = view.index.live
                for allowed_by in limits:
                    left &= allowed_by
                found |= {
                    doc
                    for doc, title in rows
                    if left & view.index.bit(doc) and (not words or _names(title, words))
                }
            matches = [doc for doc, _ in rows if doc in found]
            return cards(view.con, matches[:limit]), len(matches)


def _names(title: str, words: list[str]) -> bool:
    title = fold(title)
    return any(w in title for w in words)
