"""Work in lanes, and steps that repeat."""

from __future__ import annotations

import asyncio
from collections import Counter

import pytest

from lynxlib.core.lanes import Lanes
from lynxlib.core.repeat import repeat


async def test_a_slow_lane_does_not_hold_up_another() -> None:
    release = asyncio.Event()
    finished: list[str] = []

    async def work(item: str) -> str:
        if item.startswith("slow"):
            await release.wait()
        return item

    async def done(item: str) -> None:
        finished.append(item)

    async with asyncio.timeout(20), Lanes(work, done, parallel=3) as lanes:
        for n in range(5):
            lanes.put("slow", f"slow{n}", workers=2)
        for n in range(5):
            lanes.put("quick", f"quick{n}", workers=2)
        while len(finished) < 5:  # noqa: ASYNC110
            await asyncio.sleep(0)
        assert finished == [f"quick{n}" for n in range(5)]
        release.set()
        await lanes.join()
    assert len(finished) == 10


async def test_lanes_keep_to_their_limits() -> None:
    now: Counter[str] = Counter()
    most: Counter[str] = Counter()

    async def work(lane: str) -> None:
        for name in (lane, "all"):
            now[name] += 1
            most[name] = max(most[name], now[name])
        await asyncio.sleep(0.01)
        for name in (lane, "all"):
            now[name] -= 1

    async def done(_: None) -> None:
        pass

    async with asyncio.timeout(20), Lanes(work, done, parallel=5) as lanes:
        for lane in ("a", "b", "c") * 8:
            lanes.put(lane, lane, workers=3)
        await lanes.join()
    assert most["all"] == 5
    assert max(most["a"], most["b"], most["c"]) <= 3


async def test_there_is_room_only_while_a_slot_is_free() -> None:
    release = asyncio.Event()

    async def work(_: int) -> None:
        await release.wait()

    async def done(_: None) -> None:
        pass

    async with asyncio.timeout(20), Lanes(work, done, parallel=2) as lanes:
        lanes.put("a", 1, workers=5)
        await asyncio.sleep(0)
        await lanes.has_room()
        lanes.put("a", 2, workers=5)
        await asyncio.sleep(0)
        waiting = asyncio.create_task(lanes.has_room())
        await asyncio.sleep(0.01)
        assert not waiting.done()
        release.set()
        await waiting


async def test_a_failed_item_is_raised_once_the_others_are_done() -> None:
    finished: list[int] = []

    async def work(item: int) -> int:
        if item == 0:
            raise ValueError("boom")
        return item

    async def done(item: int) -> None:
        finished.append(item)

    async with asyncio.timeout(20), Lanes(work, done, parallel=1) as lanes:
        for n in range(4):
            lanes.put("a", n, workers=1)
        with pytest.raises(ValueError, match="boom"):
            await lanes.join()
    assert finished == [1, 2, 3]


async def test_leaving_stops_the_work() -> None:
    stopped: list[int] = []

    async def work(item: int) -> None:
        try:
            await asyncio.sleep(60)
        finally:
            stopped.append(item)

    async def done(_: None) -> None:
        pass

    async with asyncio.timeout(20):
        async with Lanes(work, done, parallel=2) as lanes:
            lanes.put("a", 1, workers=1)
            await asyncio.sleep(0.01)
        assert stopped == [1]


async def test_a_step_repeats_rests_and_survives_a_failure() -> None:
    slept: list[float] = []
    outcomes = iter([False, OSError("away"), True, False])

    async def step() -> bool:
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) == 5:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await repeat("x", 10, step, rest_s=3600, retry_s=60, sleep=sleep)
    assert slept == [10, 60, 10, 3600, 10]
