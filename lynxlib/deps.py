"""Explicit dependency container passed to commands, services and the API."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Self

from pydantic import field_validator

from lynxlib.accounts.settings import AccountSettings
from lynxlib.agent.settings import CrawlerSettings
from lynxlib.alerts.settings import AlertSettings
from lynxlib.cache import Cache, CacheSettings
from lynxlib.chat.settings import ChatSettings
from lynxlib.core.clock import Clock, SystemClock
from lynxlib.core.log import configure_logging, get_logger
from lynxlib.crawl.settings import CrawlSettings
from lynxlib.db import Database
from lynxlib.db.settings import DbSettings
from lynxlib.documents.settings import DocumentSettings
from lynxlib.fetch.settings import FetchSettings
from lynxlib.llm import LLMClient, LLMSettings, build_llm
from lynxlib.llm.usage import DbUsageSink
from lynxlib.records.settings import RecordSettings
from lynxlib.registry.settings import RegistrySettings
from lynxlib.retrieval.settings import RetrievalSettings
from lynxlib.search.settings import SearchSettings
from lynxlib.storage.settings import StorageSettings
from lynxlib.telemetry import Telemetry, TelemetrySettings, start_telemetry
from lynxlib.web.settings import WebSettings

log = get_logger("deps")


class Settings(
    DbSettings,
    CacheSettings,
    ChatSettings,  # before LLMSettings, which it extends
    CrawlerSettings,  # before the model's and records' settings, which it extends
    LLMSettings,
    WebSettings,
    FetchSettings,
    DocumentSettings,
    StorageSettings,
    RetrievalSettings,
    CrawlSettings,
    AccountSettings,
    RegistrySettings,
    SearchSettings,
    RecordSettings,
    AlertSettings,
    TelemetrySettings,
):
    """Every block's settings; an app adds its own by subclassing."""

    log_level: str = "INFO"

    @field_validator("log_level")
    @classmethod
    def _known_level(cls, v: str) -> str:
        if v.upper() not in logging.getLevelNamesMapping():
            raise ValueError("unknown level; use DEBUG, INFO, WARNING or ERROR")
        return v.upper()


@dataclass
class Deps:
    settings: Settings
    db: Database
    cache: Cache
    llm: LLMClient
    clock: Clock
    telemetry: Telemetry | None = None  # what sends the log to monitoring, if anything does

    async def aclose(self) -> None:
        """Close what is held open; one failure does not leave the rest open."""
        # The LLM goes first and the database before the cache: nothing closed is needed again.
        parts = [
            ("llm", self.llm.aclose),
            ("db", self.db.dispose),
            ("cache", self.cache.close),
        ]
        if self.telemetry is not None:  # last, to send what the others say
            parts.append(("telemetry", self.telemetry.aclose))
        for part, close in parts:
            try:
                await close()
            except Exception as exc:
                log.warning("deps.close_failed", "Could not close", part=part, error=repr(exc))

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()


def build_deps(settings: Settings, *, database_optional: bool = False) -> Deps:
    """Production wiring. Building it opens no connections and makes no LLM calls.

    It also sets up logging, so that a server and a command log at `LOG_LEVEL`. Without
    `DATABASE_URL` it raises, unless `database_optional`: then each use of the database does.
    """
    configure_logging(settings.log_level)
    telemetry = start_telemetry(settings)
    if database_optional and not settings.database_url:
        log.warning("db.unconfigured", "DATABASE_URL is not set; nothing can be read or stored")
        db = Database.unconfigured()
    else:
        db = Database.from_settings(settings)
    cache = Cache.from_settings(settings)
    clock = SystemClock()
    llm = build_llm(settings, sink=DbUsageSink(db), clock=clock, cache=cache)
    return Deps(settings=settings, db=db, cache=cache, llm=llm, clock=clock, telemetry=telemetry)
