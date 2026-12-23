"""A tool as the library offers one to a model: what to tell the model, and what runs."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from lynxlib.core.log import get_logger
from lynxlib.llm.types import ToolCall, ToolSpec

log = get_logger("llm")

MAX_PARALLEL_CALLS = 3


@dataclass(frozen=True, slots=True)
class ToolResult:
    """`content` answers the model. The rest is for the caller: the ids and rows of the records
    shown, how many there are and how many matched, and what went wrong."""

    content: str
    ids: list[str] = field(default_factory=list)
    count: int = 0
    error: str | None = None
    total: int = 0
    items: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class Tool:
    spec: ToolSpec
    run: Callable[[Mapping[str, Any]], Awaitable[ToolResult]]  # answers, never raises


def _error(message: str) -> ToolResult:
    content = json.dumps({"error": message}, separators=(",", ":"), ensure_ascii=False)
    return ToolResult(content, error=message)


async def run_tools(
    calls: Sequence[ToolCall], tools: Sequence[Tool], *, together: bool = True
) -> list[ToolResult]:
    """Run one response's tool calls; every call gets a result, in call order. Never raises.

    `together=False` runs them one after another, for tools that share one database connection.
    """
    by_name = {t.spec.name: t for t in tools}

    async def run(call: ToolCall) -> ToolResult:
        tool = by_name.get(call.name)
        if tool is None:
            return _error(f"unknown tool '{call.name}'")
        arguments: object = call.arguments  # a model can send anything
        if not isinstance(arguments, Mapping):
            return _error("arguments must be an object")
        try:
            return await tool.run(call.arguments)
        except Exception as exc:
            log.error("tool.failed", "Tool crashed", tool=call.name, error=repr(exc))
            return _error("the tool failed; try different arguments")

    todo = calls[:MAX_PARALLEL_CALLS]
    if together:
        results = list(await asyncio.gather(*(run(c) for c in todo)))
    else:
        results = [await run(c) for c in todo]
    extra = _error(f"at most {MAX_PARALLEL_CALLS} tool calls run per response")
    return results + [extra] * (len(calls) - len(todo))
