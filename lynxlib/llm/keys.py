"""Rotation over several API keys, resting the ones that just failed.

The keys are secrets: nothing here logs them, raises them or shows them in a repr.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable, Collection, Sequence


class KeyRing:
    """Picks a key at random among those not cooling down."""

    def __init__(
        self,
        keys: Sequence[str],
        cooldown_s: float,
        monotonic: Callable[[], float] = time.monotonic,
        choice: Callable[[Sequence[str]], str] = random.choice,
    ) -> None:
        self._free_at = dict.fromkeys(keys, float("-inf"))  # key -> when its cooldown ends
        self._cooldown_s = cooldown_s
        self._monotonic = monotonic
        self._choice = choice

    def __len__(self) -> int:
        return len(self._free_at)

    def pick(self, exclude: Collection[str] = ()) -> str | None:
        """A key outside `exclude`, or None when there is none.

        If every candidate is cooling down, the one free soonest is returned rather than nothing.
        """
        candidates = [k for k in self._free_at if k not in exclude]
        if not candidates:
            return None
        now = self._monotonic()
        ready = [k for k in candidates if self._free_at[k] <= now]
        if ready:
            return self._choice(ready)
        return min(candidates, key=self._free_at.__getitem__)

    def cool(self, key: str) -> None:
        """Rest `key` for the cooldown period; a key not in the ring is ignored."""
        if key in self._free_at:
            self._free_at[key] = self._monotonic() + self._cooldown_s
