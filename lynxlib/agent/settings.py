"""Settings of the agent that writes scraper scripts."""

from __future__ import annotations

from pydantic import Field

from lynxlib.llm.settings import LLMSettings
from lynxlib.records.settings import RecordSettings
from lynxlib.scripts.settings import ScriptSettings


class AgentSettings(ScriptSettings):
    crawl_max_steps: int = Field(30, ge=1)
    crawl_token_budget: int = Field(400_000, ge=1)
    crawl_max_attempts: int = Field(3, ge=1)
    crawl_parallel: int = Field(3, ge=1)
    # A whole crawl; past it, one that still claims its site is taken to be dead.
    crawl_timeout_s: float = Field(7_200, gt=0)
    crawl_stall_refusals: int = Field(3, ge=1)
    crawl_thin_text_chars: int = Field(200, ge=0)
    crawl_fill_wait_s: float = Field(4.0, ge=0)
    crawl_sample_records: int = Field(5, ge=1)
    crawl_link_samples: int = Field(3, ge=1)
    crawl_link_wait_s: float = Field(10.0, ge=0)
    crawl_step_max_output_tokens: int = Field(2_048, ge=1)
    crawl_network_list_cap: int = Field(4_000, ge=1)
    crawl_network_inspect_cap: int = Field(3_000, ge=1)
    # What a script's records must be like to be accepted; shares are of all of them.
    scrape_title_min: int = Field(2, ge=1)
    scrape_title_max: int = Field(400, ge=1)  # real titles run past 200 characters
    scrape_max_dup_ratio: float = Field(0.1, ge=0, le=1)
    scrape_detail_fill_ratio: float = Field(0.8, ge=0, le=1)


class CrawlerSettings(AgentSettings, LLMSettings, RecordSettings):
    """All that a `Crawler` reads: its own, the records' and the model's."""
