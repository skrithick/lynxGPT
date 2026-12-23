"""A tool as the library offers one to a model: what to tell the model, and what runs."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from lynxlib.llm.types import ToolSpec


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
