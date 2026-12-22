"""LLM layer: one gated client interface, an OpenAI-compatible client and its parts."""

from lynxlib.cache import Cache
from lynxlib.core.clock import Clock
from lynxlib.llm.base import GatedLLM
from lynxlib.llm.keys import KeyRing
from lynxlib.llm.pacing import RateLimiter
from lynxlib.llm.settings import LLMSettings
from lynxlib.llm.types import (
    EmbedTask,
    LLMClient,
    LLMResponse,
    Message,
    Purpose,
    Role,
    StreamChunk,
    ToolCall,
    ToolSpec,
    Usage,
    UsageRecord,
    UsageSink,
)
from lynxlib.llm.usage import LogUsageSink, MemoryUsageSink

__all__ = [
    "EmbedTask",
    "GatedLLM",
    "KeyRing",
    "LLMClient",
    "LLMResponse",
    "LLMSettings",
    "LogUsageSink",
    "MemoryUsageSink",
    "Message",
    "Purpose",
    "RateLimiter",
    "Role",
    "StreamChunk",
    "ToolCall",
    "ToolSpec",
    "Usage",
    "UsageRecord",
    "UsageSink",
    "build_llm",
]


def build_llm(
    settings: LLMSettings,
    sink: UsageSink | None = None,
    clock: Clock | None = None,
    cache: Cache | None = None,
) -> LLMClient:
    """The production client; one instance is shared so pacing holds across all users."""
    from lynxlib.llm.client import OpenAIClient  # the SDK is slow to import

    pacer = RateLimiter(settings.llm_rpm)
    return OpenAIClient(settings, sink=sink, pacer=pacer, clock=clock, cache=cache)
