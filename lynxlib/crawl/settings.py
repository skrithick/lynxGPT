"""Crawl settings."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from lynxlib.core.config import BaseConfig


class CrawlSettings(BaseConfig):
    crawl_max_pages: int = Field(1000, ge=0)  # 0: no limit
    crawl_max_depth: int = Field(3, ge=0)  # 0: no limit
    crawl_delay_s: float = Field(0.2, ge=0)
    crawl_concurrency: int = Field(7, ge=1)
    crawl_threshold: Literal["low", "high"] = "low"  # "high": ask the LLM where rules do not decide
