"""LLM settings."""

from __future__ import annotations

from typing import Any, Literal, Self
from zoneinfo import ZoneInfo

from pydantic import Field, field_validator, model_validator

from lynxlib.core.config import BaseConfig, CsvList
from lynxlib.llm.types import Purpose


class LLMSettings(BaseConfig):
    llm_api_keys: CsvList = Field(default_factory=list, repr=False)
    # Any OpenAI-compatible endpoint.
    llm_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai/"
    # Embeddings are Voyage AI's, over its own API. The chat keys are never sent there.
    llm_embed_api_keys: CsvList = Field(default_factory=list, repr=False)
    llm_embed_base_url: str = "https://api.voyageai.com/v1/"
    # Sent with each call to `llm_base_url`, for options that only its provider knows.
    llm_extra_body: dict[str, Any] = Field(default_factory=dict)
    llm_enabled: bool = True
    llm_model: str = "gemini-3.5-flash-lite"
    llm_embed_model: str = "voyage-4-large"  # stored text: embedded once, searched often
    llm_embed_query_model: str = "voyage-4-lite"  # searches; must share the space of the other
    llm_embed_dim: int = 1024
    llm_embed_batch: int = Field(128, ge=1, le=1000)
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
    # Any of the next three gives each (key, model) its own pace, rest and daily quota.
    llm_models: CsvList = Field(default_factory=list)  # empty: llm_model
    llm_key_rpm: int = Field(0, ge=0)  # requests a minute of one key and model; 0: no pacing
    llm_key_tpm: int = Field(0, ge=0)  # input tokens a minute, likewise
    llm_quota_reset_tz: str = "America/Los_Angeles"  # a daily quota starts again at its midnight

    # A second provider, whose slots join the ones above for all but CHAT calls. Off without keys.
    llm_alt_api_keys: CsvList = Field(default_factory=list, repr=False)
    llm_alt_base_url: str = ""
    llm_alt_models: CsvList = Field(default_factory=list)
    llm_alt_key_rpm: int = Field(0, ge=0)
    llm_alt_key_tpm: int = Field(0, ge=0)
    llm_alt_extra_body: dict[str, Any] = Field(
        default_factory=dict
    )  # sent with each call, in place of reasoning_effort

    @model_validator(mode="after")
    def _alt_is_whole(self) -> Self:
        if self.llm_alt_api_keys and not (self.llm_alt_base_url and self.llm_alt_models):
            raise ValueError("LLM_ALT_API_KEYS needs LLM_ALT_BASE_URL and LLM_ALT_MODELS")
        return self

    @field_validator("llm_temperature", mode="before")
    @classmethod
    def _blank_is_unset(cls, v: object) -> object:
        return None if isinstance(v, str) and not v.strip() else v

    @model_validator(mode="after")
    def _one_vector_space(self) -> Self:
        """Vectors of unlike models can be compared without an error, and find nonsense."""
        document, query = self.llm_embed_model, self.llm_embed_query_model
        if document != query and not all(m.startswith("voyage-4") for m in (document, query)):
            raise ValueError(
                "LLM_EMBED_QUERY_MODEL must be LLM_EMBED_MODEL, unless both are voyage-4 models"
            )
        return self

    @field_validator("llm_model")
    @classmethod
    def _bare_model_name(cls, v: str) -> str:
        """Accept the `gemini/<model>` spelling; the endpoint wants the bare name."""
        return v.removeprefix("gemini/")

    @field_validator("llm_models")
    @classmethod
    def _bare_model_names(cls, v: list[str]) -> list[str]:
        return list(dict.fromkeys(name.removeprefix("gemini/") for name in v))

    @field_validator("llm_quota_reset_tz")
    @classmethod
    def _known_zone(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (KeyError, OSError) as exc:
            raise ValueError("unknown time zone; use a name such as Europe/Paris") from exc
        return v

    def budget_for(self, purpose: Purpose) -> int:
        """Input-token budget for one call of the given purpose."""
        return int(getattr(self, f"llm_budget_{purpose}"))
