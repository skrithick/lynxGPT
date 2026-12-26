"""The functions with which an app reports what it does. Each writes one log line of a fixed event,
so that the same dashboard reads every app: `run.*`, `source.read` and `gauge.read`."""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import secrets
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from pydantic import BaseModel

from lynxlib.core.errors import LynxError
from lynxlib.core.log import bind, get_logger

log = get_logger("telemetry")

Gauge = Callable[[], Awaitable[Mapping[str, float | None]]]

SMALL_SOURCE = 10  # one with fewer records may lose half of them on an ordinary day


class Run(dict[str, Any]):
    """The fields of a run's last line: set what it did, as in `run["added"] = 3`."""


@contextmanager
def track_run(name: str, *, quiet: bool = False) -> Iterator[Run]:
    """Log how a piece of work ended, `run.done`, `run.failed` or `run.stopped`, and its time.

    `name` is `<app>.<work>`. Every line logged inside carries it, and a `run_id`. With `quiet`, for
    work that is looked for all the time, a run whose numbers are all zero is a debug line.
    """
    run, started = Run(), time.monotonic()

    def fields() -> dict[str, Any]:
        return {**run, "seconds": round(time.monotonic() - started, 2)}

    with bind(app=name.partition(".")[0], run=name, run_id=secrets.token_hex(4)):
        try:
            yield run
        except LynxError as exc:  # expected: another run is on, or a setting is missing
            log.warning("run.failed", "A run failed", **fields(), error=type(exc).__name__)
            raise
        except Exception as exc:
            log.error("run.failed", "A run failed", **fields(), error=type(exc).__name__)
            raise
        except BaseException:
            log.info("run.stopped", "A run was stopped", **fields())
            raise
        idle = quiet and not any(run.values())
        (log.debug if idle else log.info)("run.done", "A run ended", **fields())


def tracked[**P, R](
    name: str, *, quiet: bool = False
) -> Callable[[Callable[P, Awaitable[R]]], Callable[P, Awaitable[R]]]:
    """`track_run` around every call of an async function, with the numbers in what it returns."""

    def wrap(work: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
        @functools.wraps(work)
        async def call(*args: P.args, **kwargs: P.kwargs) -> R:
            with track_run(name, quiet=quiet) as run:
                result = await work(*args, **kwargs)
                run.update(_numbers(result))
                return result

        return call

    return wrap


def _numbers(result: object) -> dict[str, Any]:
    """The counts in what a run returned: a number, a mapping, a dataclass or a model."""
    if isinstance(result, (int, float)):
        return {"count": result}
    if isinstance(result, BaseModel):
        result = dict(result)
    elif dataclasses.is_dataclass(result) and not isinstance(result, type):
        result = {f.name: getattr(result, f.name) for f in dataclasses.fields(result)}
    found: dict[str, Any] = {}
    for key, value in result.items() if isinstance(result, Mapping) else ():
        if isinstance(value, (int, float)):
            found[key] = value
        elif isinstance(value, Mapping):
            numbers = {k: v for k, v in value.items() if isinstance(v, (int, float))}
            found |= {f"{key}_{k}": v for k, v in numbers.items()} or {key: len(value)}
        elif isinstance(value, (list, tuple, set)):
            found[key] = len(value)
        elif isinstance(value, str) and key in ("stopped_by", "held", "skipped"):
            found[key] = value
    return found


def report_source(
    name: str,
    *,
    ok: bool,
    status: str,
    found: int = 0,
    before: int | None = None,
    seconds: float = 0.0,
    problem: str | None = None,
    **fields: Any,
) -> None:
    """Log that one of many sources was read. `before` is how many records it had the last time: a
    source that worked and has less than half of them is marked `dropped`."""
    dropped = ok and before is not None and before >= SMALL_SOURCE and found < before / 2
    log.info(
        "source.read",
        "A source was read",
        source=name,
        ok=ok,
        status=status,
        found=found,
        before=before,
        dropped=dropped,
        seconds=round(seconds, 1),
        problem=problem,
        **fields,
    )


async def measure(
    gauges: Mapping[str, Gauge],
    every_s: float,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Log the numbers of each gauge, by `<app>.<what>`, for ever, `every_s` seconds apart."""
    while every_s > 0:
        for name, read in gauges.items():
            with bind(app=name.partition(".")[0], gauge=name):
                try:
                    log.info("gauge.read", "Sizes were read", **await read())
                except LynxError as exc:  # not ready yet
                    log.info("gauge.waiting", "Nothing to read yet", error=type(exc).__name__)
                except Exception as exc:  # the next time it may work
                    log.warning("gauge.failed", "Could not read sizes", error=type(exc).__name__)
        await sleep(every_s)
