"""Settings of the agent that writes scraper scripts."""

from __future__ import annotations

from pydantic import Field

from lynxlib.scripts.settings import ScriptSettings


class AgentSettings(ScriptSettings):
    crawl_max_steps: int = Field(30, ge=1)
    crawl_token_budget: int = Field(400_000, ge=1)
    crawl_max_attempts: int = Field(3, ge=1)
    crawl_parallel: int = Field(3, ge=1)
    crawl_stall_refusals: int = Field(3, ge=1)
    crawl_thin_text_chars: int = Field(200, ge=0)
    crawl_fill_wait_s: float = Field(4.0, ge=0)
    crawl_sample_records: int = Field(5, ge=1)
    crawl_link_samples: int = Field(3, ge=1)
    crawl_link_wait_s: float = Field(10.0, ge=0)
    crawl_step_max_output_tokens: int = Field(2_048, ge=1)
    crawl_network_list_cap: int = Field(4_000, ge=1)
    crawl_network_inspect_cap: int = Field(3_000, ge=1)
