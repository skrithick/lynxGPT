"""Everything the app's operations work with, in one object."""

from __future__ import annotations

from collections.abc import Callable

from lynxlib.deps import Deps
from lynxlib.documents import Converter
from lynxlib.fetch import Fetcher
from lynxlib.retrieval import Corpus, Source
from lynxlib.storage import FileStore
from nitt.models import Notice, SitePage
from nitt.rules import RULES
from nitt.settings import NittSettings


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
                "notices": Source(id=Notice.id, title=Notice.title, url=Notice.canonical_url),
                "site_pages": Source(id=SitePage.id, title=SitePage.title, url=SitePage.url),
            },
            settings=deps.settings,
        )
        self._fetcher = fetcher
        self._converter = converter

    def fetcher(self) -> Fetcher:
        """A new client for the institute's site only. The caller closes it."""
        if self._fetcher:
            return self._fetcher()
        return Fetcher(
            self.deps.settings, allowed_domains=RULES.allowed_domains, delay_s=0.1, per_host=6
        )

    def converter(self) -> Converter:
        """A new one for each run, as `Converter` asks. The caller closes it."""
        return self._converter() if self._converter else Converter(self.deps.settings)
