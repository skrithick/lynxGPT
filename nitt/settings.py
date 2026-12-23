"""The app's own settings."""

from __future__ import annotations

from pathlib import Path

from lynxlib.core.config import BaseConfig


class NittSettings(BaseConfig):
    nitt_sitemap_path: Path = Path("data/sitemap.json")  # the crawl's list of pages
