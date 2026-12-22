"""LLM settings."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, field_validator

from lynxlib.core.config import BaseConfig, CsvList
from lynxlib.llm.types import Purpose


class LLMSettings(BaseConfig):
    llm_api_keys: CsvList = Field(default_factory=list, repr=False)
    # Any OpenAI-compatible endpoint.
    llm_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai/"
    llm_embed_api_keys: CsvList = Field(default_factory=list, repr=False)  # empty: the chat keys
    llm_embed_base_url: str = ""  # empty: llm_base_url
    llm_enabled: bool = True
    llm_model: str = "gemini-3.5-flash-lite"
    llm_embed_model: str = "gemini-embedding-001"
    llm_embed_dim: int = 768
    llm_embed_batch: int = Field(50, ge=1)
    llm_embed_concurrency: int = 4
    llm_embed_docs_per_minute: int = 0
    llm_rpm: int = 0
    llm_max_retries: int = 3
    llm_backoff_base_s: float = 2.0
    llm_backoff_max_s: float = 60.0
    llm_timeout_s: float = 90.0
    llm_interactive_timeout_s: float = 30.0
    llm_query_embed_timeout_s: float = 5.0
    llm_query_embed_ttl_s: int = 86_400
    llm_key_cooldown_s: float = 60.0
    llm_chars_per_token: float = 3.0
    llm_reasoning_effort: str = "low"  # "" sends nothing
    llm_chat_reasoning_effort: str = "none"  # someone is waiting on these calls
    llm_budget_chat: int = 16_000
    llm_budget_embedding: int = 60_000
    llm_budget_agent: int = 30_000
    llm_budget_review: int = 8_000
    llm_max_output_tokens: int = 4_096
    # The field the limit is sent in; some OpenAI models refuse `max_tokens`.
    llm_max_tokens_param: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    llm_temperature: float | None = None

    @field_validator("llm_temperature", mode="before")
    @classmethod
    def _blank_is_unset(cls, v: object) -> object:
        return None if isinstance(v, str) and not v.strip() else v

    @field_validator("llm_model", "llm_embed_model")
    @classmethod
    def _bare_model_name(cls, v: str) -> str:
        """Accept the `gemini/<model>` spelling; the endpoint wants the bare name."""
        return v.removeprefix("gemini/")

    def budget_for(self, purpose: Purpose) -> int:
        """Input-token budget for one call of the given purpose."""
        return int(getattr(self, f"llm_budget_{purpose}"))
