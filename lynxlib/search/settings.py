"""Search settings."""

from __future__ import annotations

from pydantic import Field

from lynxlib.records.settings import RecordSettings


class SearchSettings(RecordSettings):
    """With the record settings, whose `diff_text_max` also limits what a model is shown."""

    chat_result_limit: int = Field(8, ge=1)  # records, or changes, one tool call returns
    chat_snippet_chars: int = Field(240, ge=0)  # characters of a record's text shown with it
