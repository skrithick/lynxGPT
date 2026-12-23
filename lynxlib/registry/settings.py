"""Registry settings."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field

from lynxlib.core.config import BaseConfig

MAX_INTERVAL_H = 24 * 30


class RegistrySettings(BaseConfig):
    scrape_default_interval_h: int = Field(24, ge=1, le=MAX_INTERVAL_H)
    sites_file: Path = Path("sites.yaml")
