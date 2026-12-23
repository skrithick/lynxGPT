"""Record settings."""

from __future__ import annotations

from pydantic import Field

from lynxlib.core.config import BaseConfig


class RecordSettings(BaseConfig):
    # Syncs in a row that a record must be missing from before it counts as removed.
    scrape_misses_to_remove: int = Field(3, ge=1)
    diff_text_max: int = Field(200, ge=1)  # characters of a value kept in the change log
