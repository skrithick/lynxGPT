"""The app's own settings."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field, field_validator

from lynxlib.core.config import BaseConfig
from lynxlib.db import normalize_url


class NittSettings(BaseConfig):
    # Where this app's tables are, if not in DATABASE_URL. Holds the password.
    nitt_database_url: str = Field("", repr=False)
    nitt_sitemap_path: Path = Path("data/sitemap.json")  # the crawl's list of pages
    # Notices or pages that an ingest uploads, converts and embeds at the same time.
    nitt_ingest_at_once: int = Field(4, ge=1)
    nitt_notices_every_minutes: int = Field(120, ge=10)  # how often `lynx nitt worker` looks
    # Per IP address. Students behind one campus or hostel network share an address.
    nitt_questions_per_minute: int = 30  # 0: no limit
    nitt_questions_per_day: int = 5_000  # of everybody together, by UTC day; 0: no limit

    @field_validator("nitt_database_url")
    @classmethod
    def _normalize(cls, v: str) -> str:
        return normalize_url(v)
