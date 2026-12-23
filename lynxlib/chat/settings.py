"""Chat settings."""

from __future__ import annotations

from pydantic import Field

from lynxlib.llm import LLMSettings


class ChatSettings(LLMSettings):
    """With the LLM settings, whose `llm_chars_per_token` sizes the history."""

    chat_max_rounds: int = Field(3, ge=1)  # model calls in one turn; the last is offered no tools
    chat_history_budget: int = Field(12_000, ge=0)  # input tokens a conversation is trimmed to
    cache_ai_search_ttl_s: int = 600  # the same search and pick reuses the answer; 0 = never
    rate_chat_per_user: int = 20  # assistant messages per user in a window; 0 = no limit
    rate_llm_window_s: int = 60  # the length of that window, in seconds
