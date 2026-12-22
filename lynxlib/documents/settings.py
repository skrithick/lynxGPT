"""Document settings."""

from __future__ import annotations

from pydantic import Field, SecretStr

from lynxlib.core.config import BaseConfig


class DocumentSettings(BaseConfig):
    pdf_min_chars_per_page: int = Field(100, ge=0)  # a text layer thinner than this is a scan
    html_min_chars: int = Field(200, ge=0)  # main content shorter than this needs rendering
    firecrawl_api_key: SecretStr = SecretStr("")
    firecrawl_max_pages: int = Field(10, ge=1)  # pages of one PDF sent for OCR
    firecrawl_requests_per_minute: int = Field(10, ge=1)
