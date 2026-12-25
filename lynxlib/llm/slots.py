"""Spread calls over every key and model, each at the pace its quota allows.

Quotas usually belong to an account or project, not a key: keys of one share them. Nothing here
talks to a provider, and state is kept in memory: after a restart a used-up slot is learnt again
from the provider's refusal. The keys are secrets: nothing here logs them or shows them in a repr.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from lynxlib.core.clock import Clock
from lynxlib.core.errors import LLMAuthError, LLMCallError, LLMQuotaError, LLMRateLimitError
from lynxlib.core.log import get_logger

log = get_logger("llm")

MAX_STRIKES = 6  # rate limits in a row before a slot is taken to be out for the day
LONGEST_BACKOFF_S = 120.0
LONGEST_REST_S = 900.0  # asked to wait longer than this, a slot is out for the day too


@dataclass(eq=False)
class Slot:
    """One key with one model. Times are seconds since the epoch."""

    number: int  # what logs call it, in place of the key
    key: str = field(repr=False)
    model: str
    url: str = ""  # the provider's
    rpm: int = 0  # calls a minute; 0: no pacing
    tpm: int = 0  # tokens a minute, likewise
    next_at: float = 0.0  # when its pacing lets the next call start
    rests_until: float = 0.0
    struck_at: float = 0.0
    strikes: int = 0
    spent: bool = False  # out of quota until `rests_until`
    dropped: bool = False  # refused key or unknown model


def next_reset(now: datetime, tz: str) -> datetime:
    """The next midnight in `tz`, when a daily quota starts again."""
    zone = ZoneInfo(tz)
    tomorrow = now.astimezone(zone).date() + timedelta(days=1)
    return datetime(tomorrow.year, tomorrow.month, tomorrow.day, tzinfo=zone)


class KeySlots:
    """Each call goes to the slot free soonest, and slots run side by side."""

    def __init__(
        self,
        keys: Sequence[str],
        models: Sequence[str],
        *,
        rpm: int,
        tpm: int,
        reset_tz: str,
        clock: Clock,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        url: str = "",
    ) -> None:
        self.slots: list[Slot] = []
        self.add(keys, models, url=url, rpm=rpm, tpm=tpm)
        self._reset_tz = reset_tz
        self._clock = clock
        self._sleep = sleep

    def add(
        self, keys: Sequence[str], models: Sequence[str], *, url: str, rpm: int, tpm: int
    ) -> None:
        """Slots for each key with each model of one provider."""
        for model in models:
            for key in dict.fromkeys(keys):
                self.slots.append(Slot(len(self.slots) + 1, key, model, url, rpm, tpm))

    def now(self) -> float:
        return self._clock.now().timestamp()

    @staticmethod
    def _free_at(slot: Slot, paced: bool) -> float:
        return max(slot.next_at, slot.rests_until) if paced else slot.rests_until

    def _pick(self, last_error: LLMCallError | None, models: Collection[str], paced: bool) -> Slot:
        """The slot of `models` free soonest. Raises when none can answer today."""
        now = self.now()
        for slot in self.slots:
            if slot.spent and slot.rests_until <= now:
                slot.spent, slot.strikes = False, 0
        usable = [s for s in self.slots if s.model in models and not s.dropped]
        if not usable:
            if last_error is None:
                raise LLMAuthError("Every model key or model was refused")
            raise last_error
        ready = [s for s in usable if not s.spent]
        if not ready:
            back = datetime.fromtimestamp(
                min(s.rests_until for s in usable), ZoneInfo(self._reset_tz)
            )
            raise LLMQuotaError(f"Every model key is out of quota until {back:%Y-%m-%d %H:%M %Z}")
        # Of several free now, the least used: that only matters to a call that ignores the pace.
        return min(ready, key=lambda s: (max(now, self._free_at(s, paced)), s.next_at))

    async def reserve(
        self,
        tokens: int,
        last_error: LLMCallError | None,
        max_wait_s: float | None = None,
        *,
        models: Collection[str],
        paced: bool = True,
    ) -> Slot:
        """Take the next free place on a slot of one of the `models` and wait for it.

        A call that is not `paced` waits only for a slot the provider refused. It still counts, so
        the paced ones after it wait longer.

        With `max_wait_s`, a longer wait raises instead: the last error, if there was one.
        """
        while True:
            slot = self._pick(last_error, models, paced)
            gap = max(
                60.0 / slot.rpm if slot.rpm else 0.0,
                tokens * 60.0 / slot.tpm if slot.tpm else 0.0,
            )
            now = self.now()
            start = max(now, self._free_at(slot, paced))
            if max_wait_s is not None and start - now > max_wait_s:
                raise last_error or LLMRateLimitError("Every model key is resting")
            slot.next_at = max(start, slot.next_at) + gap
            if start > now:
                await self._sleep(start - now)
            if not slot.dropped and slot.rests_until <= start:
                return slot  # otherwise it was rested while we waited: choose again

    def rate_limited(self, slot: Slot, hint_s: float | None, started: float) -> None:
        """Rest the slot for as long as asked, or longer each time in a row."""
        if started < slot.struck_at:  # sent before the last refusal, so it says nothing new
            return
        now = self.now()
        slot.strikes += 1
        slot.struck_at = now
        backoff = min(5.0 * 2 ** (slot.strikes - 1), LONGEST_BACKOFF_S)
        rest = backoff if hint_s is None else max(1.0, hint_s)
        if slot.strikes >= MAX_STRIKES or rest > LONGEST_REST_S:
            self.spend(slot)
        else:
            slot.next_at = slot.rests_until = now + rest

    def spend(self, slot: Slot) -> None:
        """Out of daily quota: rest it until the quota starts again."""
        reset = next_reset(self._clock.now(), self._reset_tz)
        slot.spent, slot.rests_until = True, reset.timestamp()
        log.warning(
            "llm.slot_spent",
            "A key is out of its daily quota",
            slot=slot.number,
            model=slot.model,
            until=reset.isoformat(),
        )

    def drop_key(self, slot: Slot) -> None:
        for other in self.slots:
            other.dropped = other.dropped or other.key == slot.key
        log.warning("llm.key_dropped", "A key was refused", slot=slot.number)

    def drop_model(self, slot: Slot) -> None:
        for other in self.slots:
            other.dropped = other.dropped or other.model == slot.model
        log.warning("llm.model_dropped", "A model does not exist", model=slot.model)

    def delay(self, slot: Slot, seconds: float) -> None:
        """Hold one slot back, so that the next try prefers another."""
        slot.next_at = max(slot.next_at, self.now() + seconds)
