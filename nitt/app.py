"""Everything the app's operations work with, in one object."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from sqlalchemy import ColumnElement, case
from sqlalchemy.orm import InstrumentedAttribute

from lynxlib.db import Database
from lynxlib.deps import Deps
from lynxlib.documents import Converter
from lynxlib.fetch import Fetcher
from lynxlib.retrieval import Corpus, Source
from lynxlib.storage import FileStore
from nitt.models import Notice, SitePage
from nitt.rules import SITE_DOMAINS
from nitt.settings import NittSettings

# Measured on 24,000 chunks and 43 questions: at the default of 40 the index missed the nearest
# chunk for 8 of them, at 400 for none, in about the same time.
SEARCH_WIDTH = 400


def _same_pdf(
    hash_: InstrumentedAttribute[str], is_pdf: ColumnElement[bool]
) -> ColumnElement[str | None]:
    """The change hash of a PDF, by which copies of one file are known. Not of a page: pages built
    by JavaScript can have the same local text and say different things."""
    return case((is_pdf & (hash_ != ""), hash_), else_=None)


class Nitt:
    """Building it connects to nothing. `store`, `fetcher` and `converter` are for tests."""

    def __init__(
        self,
        deps: Deps,
        settings: NittSettings | None = None,
        *,
        store: FileStore | None = None,
        fetcher: Callable[[], Fetcher] | None = None,
        converter: Callable[[], Converter] | None = None,
    ) -> None:
        self.deps = deps
        self.settings = settings or NittSettings()
        self.store = store or FileStore(deps.settings)
        self.corpus = Corpus(
            deps.db,
            deps.llm,
            name="nitt",
            sources={
                "notices": Source(
                    id=Notice.id,
                    title=Notice.title,
                    url=Notice.canonical_url,
                    same=_same_pdf(Notice.current_hash, Notice.canonical_url.ilike("%.pdf")),
                ),
                "site_pages": Source(
                    id=SitePage.id,
                    title=SitePage.title,
                    url=SitePage.url,
                    same=_same_pdf(SitePage.content_hash, SitePage.content_type == "pdf"),
                ),
            },
            settings=deps.settings,
            search_width=SEARCH_WIDTH,
        )
        self._fetcher = fetcher
        self._converter = converter

    def fetcher(self) -> Fetcher:
        """A new client for the institute's domain only. The caller closes it."""
        if self._fetcher:
            return self._fetcher()
        return Fetcher(self.deps.settings, allowed_domains=SITE_DOMAINS, delay_s=0.1, per_host=6)

    def converter(self) -> Converter:
        """A new one for each run, as `Converter` asks. The caller closes it."""
        return self._converter() if self._converter else Converter(self.deps.settings)


def build_nitt(deps: Deps, settings: NittSettings | None = None) -> Nitt:
    """`Nitt` on its own database where `NITT_DATABASE_URL` names one, else on that of `deps`.

    Accounts and model usage stay in the database of `deps`. Whoever calls this closes
    `nitt.deps.db` if it is not `deps.db`; closing `deps` does not.
    """
    settings = settings or NittSettings()
    if settings.nitt_database_url:
        own = Database.from_settings(deps.settings, settings.nitt_database_url)
        deps = replace(deps, db=own)
    return Nitt(deps, settings)
