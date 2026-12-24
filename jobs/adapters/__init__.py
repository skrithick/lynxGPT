"""Job-board platforms read through their own API or pages, one module each.

A module `jobs/adapters/<platform>.py` has:

- `match(url) -> dict | None`: the board's config from any URL on it, or None if it is not ours.
- `async fetch(config, http, known) -> Listing`: every job in India. `known` holds the `ats_id`s
  whose stored text is still good, so their detail request is skipped (and `description` left out).
- optionally `async probe(config, http) -> int`: how many jobs in India, in one or two requests.
"""

from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Awaitable, Callable
from collections.abc import Set as AbstractSet
from functools import lru_cache
from typing import Any, Protocol

from jobs.listing import Listing
from lynxlib.fetch import AsyncFetcher

Probe = Callable[[dict[str, Any], AsyncFetcher], Awaitable[int]]


class Adapter(Protocol):
    def match(self, url: str) -> dict[str, Any] | None: ...

    async def fetch(
        self, config: dict[str, Any], http: AsyncFetcher, known: AbstractSet[str]
    ) -> Listing: ...


@lru_cache(maxsize=1)
def adapters() -> dict[str, Adapter]:
    """Every platform module by name."""
    names = sorted(m.name for m in pkgutil.iter_modules(__path__) if not m.name.startswith("_"))
    return {n: importlib.import_module(f"{__name__}.{n}") for n in names}


def detect(url: str) -> tuple[str, dict[str, Any]] | None:
    """The platform and config that a URL belongs to."""
    for name, adapter in adapters().items():
        if (config := adapter.match(url)) is not None:
            return name, config
    return None


async def probe(platform: str, config: dict[str, Any], http: AsyncFetcher) -> int:
    """How many jobs in India a board lists."""
    adapter = adapters()[platform]
    quick: Probe | None = getattr(adapter, "probe", None)
    if quick is not None:
        return await quick(config, http)
    return len((await adapter.fetch(config, http, frozenset())).records)
