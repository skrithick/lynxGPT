"""Explicit dependency container passed to commands, services and the API."""

from __future__ import annotations

from dataclasses import dataclass

from lynxlib.cache import Cache, CacheSettings
from lynxlib.core.clock import Clock, SystemClock
from lynxlib.db import Database
from lynxlib.db.settings import DbSettings
from lynxlib.llm import LLMClient, LLMSettings, build_llm
from lynxlib.llm.usage import DbUsageSink
from lynxlib.web.settings import WebSettings


class Settings(DbSettings, CacheSettings, LLMSettings, WebSettings):
    """Every block's settings; an app adds its own by subclassing."""

    log_level: str = "INFO"


@dataclass
class Deps:
    settings: Settings
    db: Database
    cache: Cache
    llm: LLMClient
    clock: Clock


def build_deps(settings: Settings) -> Deps:
    """Production wiring. Building it opens no connections and makes no LLM calls."""
    db = Database.from_settings(settings)
    cache = Cache.from_settings(settings)
    clock = SystemClock()
    llm = build_llm(settings, sink=DbUsageSink(db), clock=clock, cache=cache)
    return Deps(settings=settings, db=db, cache=cache, llm=llm, clock=clock)
