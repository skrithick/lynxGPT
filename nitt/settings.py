"""The app's own settings."""

from __future__ import annotations

from pathlib import Path

from lynxlib.core.config import BaseConfig


class NittSettings(BaseConfig):
    nitt_sitemap_path: Path = Path("data/sitemap.json")  # the crawl's list of pages
    # Per IP address. Students behind one campus or hostel network share an address.
    nitt_questions_per_minute: int = 30  # 0: no limit
    nitt_questions_per_day: int = 5_000  # of everybody together, by UTC day; 0: no limit
