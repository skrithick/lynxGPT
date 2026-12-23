"""Settings of scraper scripts. All of them reach the child process, so none may be secret."""

from __future__ import annotations

from pydantic import Field

from lynxlib.core.config import BaseConfig, CsvList


class ScriptSettings(BaseConfig):
    sdk_request_delay_s: float = Field(1.0, ge=0)
    sdk_retries: int = Field(3, ge=0)
    sdk_timeout_s: float = Field(30.0, gt=0)
    sdk_user_agent: str = "LynxBot/1.0 (+crawler; contact: admin@localhost)"
    sdk_max_pages: int = Field(1_000, ge=1)  # 10-a-page sites need hundreds
    sdk_detail_workers: int = Field(4, ge=1)
    scrape_timeout_s: float = Field(1_800.0, gt=0)  # for one whole script
    crawl_viewport_width: int = Field(1280, ge=1)
    crawl_viewport_height: int = Field(900, ge=1)
    crawl_nav_timeout_s: float = Field(30.0, gt=0)
    # Exact host names a script may reach although their address is not public; the operator's
    # alone to set. Allowed domains do not open private addresses.
    sdk_private_hosts: CsvList = Field(default_factory=list)
