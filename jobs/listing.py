"""What every tier returns: raw records, before any cleaning.

A record is a dict. `title` and `url` (absolute) are required. Optional: `ats_id` (the board's own
stable id), `location` ("; " between several places), `description` (HTML or plain text, structure
kept), `posted_date`, `job_type`, `experience_level`, `salary_text`, `company` (only if the board
names the employer), `skills` (list). Leave a key out when the source does not say.
A job sent without a `description` keeps the text already stored for it. An empty one says that the
job's page was read and has no text, so it isn't opened again for a while.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

Record = dict[str, Any]


@dataclass
class Listing:
    records: list[Record]
    complete: bool = True  # False: some jobs may be missing, so none is counted as gone


class Known(set[str]):
    """The `ats_id`s of a board whose page need not be read now."""

    def __init__(self, ids: Iterable[str] = (), places: dict[str, str] | None = None) -> None:
        super().__init__(ids)
        # Stored locations, for Workday: its list only says "2 Locations".
        self.places = places or {}
