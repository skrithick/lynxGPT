"""Scripted fake LLM: replays queued responses, records every call, fails when empty."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import deque
from collections.abc import AsyncGenerator, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from lynxlib.cache import Cache
from lynxlib.core.errors import LLMDisabledError
from lynxlib.llm.base import GatedLLM
from lynxlib.llm.settings import LLMSettings
from lynxlib.llm.types import (
    EmbedTask,
    LLMResponse,
    Message,
    Purpose,
    StreamChunk,
    ToolCall,
    ToolSpec,
    Usage,
    UsageSink,
)


class FakeExhausted(AssertionError):
    """The scripted queue ran dry: the code made an LLM call the test did not expect."""


@dataclass(slots=True)
class FakeCall:
    method: str
    purpose: Purpose
    messages: list[Message]
    tools: list[ToolSpec]
    json_schema: dict[str, Any] | None
    estimate: int
    temperature: float | None = None
    max_output_tokens: int = 0  # 0 for an embedding


Scripted = LLMResponse | str | dict[str, Any] | BaseException | Callable[[FakeCall], Any]


def tool_call(name: str, call_id: str | None = None, **arguments: Any) -> LLMResponse:
    """Scripted response that asks for one tool call."""
    return LLMResponse(tool_calls=(ToolCall(call_id or f"call_{name}", name, arguments),))


def _as_response(item: Any, call: FakeCall) -> LLMResponse:
    if callable(item) and not isinstance(item, (LLMResponse, dict, str)):
        item = item(call)
    if isinstance(item, BaseException):
        raise item
    if isinstance(item, LLMResponse):
        resp = item
    elif isinstance(item, dict):
        resp = LLMResponse(text=json.dumps(item))
    else:
        resp = LLMResponse(text=str(item))
    out = max(1, math.ceil(len(resp.text) / 4))
    return LLMResponse(
        text=resp.text,
        tool_calls=resp.tool_calls,
        usage=resp.usage if resp.usage.input_tokens else Usage(call.estimate, out),
        model=resp.model or "fake",
        finish_reason=resp.finish_reason or "stop",
    )


class FakeLLM(GatedLLM):
    model_name = "fake"

    def __init__(
        self,
        script: Iterable[Scripted] = (),
        *,
        settings: LLMSettings | None = None,
        sink: UsageSink | None = None,
        enabled: bool = True,
        stream_chunk_chars: int = 12,
        cache: Cache | None = None,
    ) -> None:
        super().__init__(settings or LLMSettings(_env_file=None), sink, cache=cache)
        self.queue: deque[Scripted] = deque(script)
        self.calls: list[FakeCall] = []
        self.enabled = enabled
        self.chunk = stream_chunk_chars

    def push(self, *items: Scripted) -> None:
        self.queue.extend(items)

    def ensure_ready(self, purpose: Purpose = Purpose.CHAT) -> None:
        if not self.enabled:
            raise LLMDisabledError("LLM calls are disabled (set LLM_ENABLED=true)")

    def _next(self, call: FakeCall) -> LLMResponse:
        self.calls.append(call)
        if not self.queue:
            raise FakeExhausted(f"FakeLLM queue empty on {call.method} ({call.purpose.value})")
        return _as_response(self.queue.popleft(), call)

    async def _generate(
        self,
        messages: Sequence[Message],
        *,
        purpose: Purpose,
        tools: Sequence[ToolSpec],
        json_schema: dict[str, Any] | None,
        max_output_tokens: int,
        temperature: float | None,
        estimate: int,
    ) -> LLMResponse:
        call = FakeCall(
            "generate",
            purpose,
            list(messages),
            list(tools),
            json_schema,
            estimate,
            temperature,
            max_output_tokens,
        )
        return self._next(call)

    async def _stream(
        self,
        messages: Sequence[Message],
        *,
        purpose: Purpose,
        tools: Sequence[ToolSpec],
        max_output_tokens: int,
        estimate: int,
        temperature: float | None = None,
    ) -> AsyncGenerator[StreamChunk]:
        call = FakeCall(
            "stream",
            purpose,
            list(messages),
            list(tools),
            None,
            estimate,
            self.settings.llm_temperature if temperature is None else temperature,
            max_output_tokens,
        )
        resp = self._next(call)
        for i in range(0, len(resp.text), self.chunk):
            yield StreamChunk(delta=resp.text[i : i + self.chunk])
        yield StreamChunk(response=resp)

    async def _embed_batch(
        self, texts: list[str], task: EmbedTask
    ) -> tuple[list[list[float]], Usage]:
        self.calls.append(
            FakeCall("embed", Purpose.EMBEDDING, [Message("user", t) for t in texts], [], None, 0)
        )
        dim = self.settings.llm_embed_dim
        return [hashed_embedding(t, dim) for t in texts], Usage(sum(len(t) // 4 for t in texts), 0)

    def calls_for(self, purpose: Purpose) -> list[FakeCall]:
        return [c for c in self.calls if c.purpose == purpose]


def hashed_embedding(text: str, dim: int) -> list[float]:
    """Deterministic bag-of-words vector, so similar texts land near each other."""
    vec = [0.0] * dim
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        h = int.from_bytes(hashlib.blake2b(word.encode(), digest_size=8).digest(), "big")
        vec[h % dim] += 1.0 if (h >> 32) & 1 else -1.0
    if not any(vec):
        vec[0] = 1.0
    return vec
