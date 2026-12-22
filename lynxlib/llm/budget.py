"""Conservative, character-based input-token estimation."""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from typing import Any

from lynxlib.llm.types import Message, ToolSpec

MESSAGE_OVERHEAD_TOKENS = 4


def estimate_text(text: str, chars_per_token: float) -> int:
    return math.ceil(len(text) / chars_per_token)


def estimate_messages(
    messages: Sequence[Message],
    chars_per_token: float,
    tools: Sequence[ToolSpec] = (),
    json_schema: dict[str, Any] | None = None,
) -> int:
    """Over-estimates on purpose: real tokenizers average ~4 chars/token, we assume fewer."""
    chars = 0
    for m in messages:
        chars += len(m.content)
        for tc in m.tool_calls:
            chars += len(tc.name) + len(json.dumps(tc.arguments))
    for t in tools:
        chars += len(t.name) + len(t.description) + len(json.dumps(t.parameters))
    if json_schema is not None:
        chars += len(json.dumps(json_schema))
    return math.ceil(chars / chars_per_token) + MESSAGE_OVERHEAD_TOKENS * len(messages)
