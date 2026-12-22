"""Conversion between `lynxlib` types and the plain dicts of the OpenAI chat format.

Providers add fields of their own to a tool call (Gemini's thought signature, for one) and refuse
the next request unless they come back, so they are carried in `ToolCall.extra`.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from lynxlib.llm.types import Message, ToolCall, ToolSpec

_CALL_FIELDS = frozenset({"id", "type", "function", "index"})


def to_wire(messages: Sequence[Message]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for m in messages:
        d: dict[str, Any] = {"role": m.role, "content": m.content}
        if m.tool_calls:
            d["tool_calls"] = [
                {
                    **(tc.extra or {}),
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)},
                }
                for tc in m.tool_calls
            ]
        if m.tool_call_id:
            d["tool_call_id"] = m.tool_call_id
        if m.name:
            d["name"] = m.name
        out.append(d)
    return out


def tools_wire(tools: Sequence[ToolSpec]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {"name": t.name, "description": t.description, "parameters": t.parameters},
        }
        for t in tools
    ]


def _parse_args(raw: str | None) -> dict[str, Any]:
    try:
        val = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {"_raw": raw}
    return val if isinstance(val, dict) else {"value": val}


def parse_tool_calls(raw: list[dict[str, Any]] | None) -> tuple[ToolCall, ...]:
    calls: list[ToolCall] = []
    for i, item in enumerate(raw or []):
        function = item.get("function") or {}
        extra = {k: v for k, v in item.items() if k not in _CALL_FIELDS and v is not None}
        calls.append(
            ToolCall(
                item.get("id") or f"call_{i}",
                function.get("name") or "",
                _parse_args(function.get("arguments")),
                extra or None,
            )
        )
    return tuple(calls)


def _merge(into: dict[str, Any], new: dict[str, Any]) -> None:
    for key, value in new.items():
        if isinstance(value, dict) and isinstance(into.get(key), dict):
            _merge(into[key], value)
        elif value is not None:
            into[key] = value


def _continues(call: dict[str, Any], piece: dict[str, Any]) -> bool:
    index, call_id = piece.get("index"), piece.get("id")
    return (index is None or index == call["index"]) and (not call_id or call_id == call["id"])


def join_tool_call_pieces(pieces: Sequence[dict[str, Any]]) -> tuple[ToolCall, ...]:
    """The tool calls of a streamed reply, in the order they first appear.

    Providers differ in how they mark a call's pieces: OpenAI by `index`, Gemini by sending each
    call whole, with an id and no index. An `index` or id that differs starts a new call.
    """
    calls: list[dict[str, Any]] = []
    for piece in pieces:
        call = next((c for c in reversed(calls) if _continues(c, piece)), None)
        if call is None:
            function = {"name": "", "arguments": ""}
            call = {"index": piece.get("index"), "id": piece.get("id"), "function": function}
            calls.append(call)
        function = piece.get("function") or {}
        for part in ("name", "arguments"):
            call["function"][part] += function.get(part) or ""
        _merge(call, {k: v for k, v in piece.items() if k not in _CALL_FIELDS})
    return parse_tool_calls(calls)
