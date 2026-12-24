"""How long the steps of one piece of work take."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager


class Stopwatch:
    """Runs from its creation. A step timed twice adds up; one that fails is counted too."""

    def __init__(self) -> None:
        self._started = time.perf_counter()
        self._steps: dict[str, float] = {}

    @contextmanager
    def step(self, name: str) -> Iterator[None]:
        started = time.perf_counter()
        try:
            yield
        finally:
            self._steps[name] = self._steps.get(name, 0.0) + time.perf_counter() - started

    def fields(self) -> dict[str, float]:
        """Milliseconds as log fields: `<step>_ms` for each step that ran, and `total_ms`."""
        total = time.perf_counter() - self._started
        taken = {**self._steps, "total": total}
        return {f"{name}_ms": round(seconds * 1000, 1) for name, seconds in taken.items()}
