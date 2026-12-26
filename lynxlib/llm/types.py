"""Provider-neutral LLM data types and the client interface."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal, Protocol

Role = Literal["system", "user", "assistant", "tool"]
EmbedTask = Literal["document", "query"]


class Purpose(StrEnum):
    """What a call is for; each purpose has its own input budget."""

    CHAT = "chat"
    EMBEDDING = "embedding"
    AGENT = "agent"
    REVIEW = "review"


@dataclass(frozen=True, slots=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]
    extra: dict[str, Any] | None = None  # provider fields that must be sent back with the call


@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(frozen=True, slots=True)
class Message:
    role: Role
    content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None
    name: str | None = None


@dataclass(frozen=True, slots=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cost: float | None = None  # in dollars, from a provider that says so


@dataclass(frozen=True, slots=True)
class LLMResponse:
    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    usage: Usage = field(default_factory=Usage)
    model: str = ""
    finish_reason: str = ""  # the provider's; "length" means the answer was cut off


@dataclass(frozen=True, slots=True)
class StreamChunk:
    """A text delta; the final chunk carries the full `response` (tool calls, usage)."""

    delta: str = ""
    response: LLMResponse | None = None


@dataclass(frozen=True, slots=True)
class UsageRecord:
    purpose: Purpose
    model: str
    input_tokens: int
    output_tokens: int
    estimated_input_tokens: int
    budget: int
    ok: bool
    at: datetime
    cost: float | None = None
    seconds: float = 0.0


class UsageSink(Protocol):
    async def record(self, rec: UsageRecord) -> None: ...


class LLMClient(Protocol):
    """One interface for generate, stream and embed; every call passes the same gates."""

    async def generate(
        self,
        messages: Sequence[Message],
        *,
        purpose: Purpose,
        tools: Sequence[ToolSpec] = (),
        json_schema: dict[str, Any] | None = None,
        budget: int | None = None,
        max_output_tokens: int | None = None,
        temperature: float | None = None,  # None: the `llm_temperature` setting
    ) -> LLMResponse: ...

    def stream(
        self,
        messages: Sequence[Message],
        *,
        purpose: Purpose,
        tools: Sequence[ToolSpec] = (),
        budget: int | None = None,
        max_output_tokens: int | None = None,
        temperature: float | None = None,
    ) -> AsyncGenerator[StreamChunk]: ...

    async def embed(self, texts: Sequence[str], *, task: EmbedTask) -> list[list[float]]: ...

    model_name: str  # the model that answers

    @property
    def embed_id(self) -> str: ...

    def ensure_ready(self, purpose: Purpose = Purpose.CHAT) -> None: ...

    def prepare(self) -> None: ...

    async def aclose(self) -> None: ...
