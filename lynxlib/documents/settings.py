"""Document settings."""

from __future__ import annotations

from pydantic import Field, SecretStr

from lynxlib.core.config import BaseConfig


class DocumentSettings(BaseConfig):
    pdf_min_chars_per_page: int = Field(100, ge=0)  # a text layer thinner than this is a scan
    html_min_chars: int = Field(200, ge=0)  # main content shorter than this needs rendering
    firecrawl_api_key: SecretStr = SecretStr("")
    # A scan costs credits per page. 0 reads every page; 10000 is the most Firecrawl takes.
    firecrawl_max_pages: int = Field(0, ge=0, le=10_000)
    firecrawl_requests_per_minute: int = Field(10, ge=0)  # 0 sends without pacing
