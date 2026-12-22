"""Shared gate logic: enabled -> configured -> budget -> call -> usage."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import math
from collections.abc import AsyncGenerator, AsyncIterator, Sequence
from typing import Any

from lynxlib.cache import Cache
from lynxlib.core.clock import Clock, SystemClock
from lynxlib.core.errors import LLMBudgetError
from lynxlib.core.log import get_logger
from lynxlib.llm.budget import estimate_messages, estimate_text
from lynxlib.llm.pacing import RateLimiter
from lynxlib.llm.settings import LLMSettings
from lynxlib.llm.types import (
    EmbedTask,
    LLMResponse,
    Message,
    Purpose,
    StreamChunk,
    ToolSpec,
    Usage,
    UsageRecord,
    UsageSink,
)
from lynxlib.llm.usage import LogUsageSink

log = get_logger("llm")


def l2_normalize(vec: Sequence[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec))
    return [x / norm for x in vec] if norm else [0.0 for _ in vec]


class GatedLLM:
    """Base client. Subclasses implement `_generate`, `_stream` and `_embed_batch`."""

    model_name = ""

    def __init__(
        self,
        settings: LLMSettings,
        sink: UsageSink | None = None,
        pacer: RateLimiter | None = None,
        clock: Clock | None = None,
        cache: Cache | None = None,
    ) -> None:
        self.settings = settings
        self.sink: UsageSink = sink or LogUsageSink()
        self.pacer = pacer or RateLimiter(settings.llm_rpm)
        self.clock = clock or SystemClock()
        self.cache = Cache() if cache is None else cache
        # Providers count every document against their quota, not every request.
        self.doc_pacer = RateLimiter(settings.llm_embed_docs_per_minute, burst=1)

    def ensure_ready(self) -> None:
        """Raise `LLMDisabledError` if calls are off or keys/model are missing."""

    def prepare(self) -> None:
        """Do any slow setup now, so the first real call doesn't pay for it."""

    def _gate(self, purpose: Purpose, estimate: int, budget: int) -> None:
        self.ensure_ready()
        if estimate > budget:
            log.warning(
                "llm.budget_rejected",
                "Call rejected: input estimate exceeds per-purpose budget",
                purpose=purpose.value,
                estimate=estimate,
                budget=budget,
            )
            raise LLMBudgetError(
                f"{purpose.value} call needs ~{estimate} input tokens, budget is {budget}"
            )

    async def _report(
        self, purpose: Purpose, estimate: int, budget: int, usage: Usage, model: str, ok: bool
    ) -> None:
        if usage.input_tokens > budget:
            log.warning(
                "llm.budget_overrun",
                "Real input tokens exceeded the budget",
                purpose=purpose.value,
                input_tokens=usage.input_tokens,
                budget=budget,
            )
        await self.sink.record(
            UsageRecord(
                purpose=purpose,
                model=model or self.model_name,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                estimated_input_tokens=estimate,
                budget=budget,
                ok=ok,
                at=self.clock.now(),
            )
        )

    async def generate(
        self,
        messages: Sequence[Message],
        *,
        purpose: Purpose,
        tools: Sequence[ToolSpec] = (),
        json_schema: dict[str, Any] | None = None,
        budget: int | None = None,
        max_output_tokens: int | None = None,
    ) -> LLMResponse:
        cap = budget if budget is not None else self.settings.budget_for(purpose)
        est = estimate_messages(messages, self.settings.llm_chars_per_token, tools, json_schema)
        self._gate(purpose, est, cap)
        try:
            resp = await self._generate(
                messages,
                purpose=purpose,
                tools=tools,
                json_schema=json_schema,
                max_output_tokens=max_output_tokens or self.settings.llm_max_output_tokens,
                estimate=est,
            )
        except Exception:
            await self._report(purpose, est, cap, Usage(), "", ok=False)
            raise
        await self._report(purpose, est, cap, resp.usage, resp.model, ok=True)
        return resp

    async def stream(
        self,
        messages: Sequence[Message],
        *,
        purpose: Purpose,
        tools: Sequence[ToolSpec] = (),
        budget: int | None = None,
        max_output_tokens: int | None = None,
    ) -> AsyncIterator[StreamChunk]:
        cap = budget if budget is not None else self.settings.budget_for(purpose)
        est = estimate_messages(messages, self.settings.llm_chars_per_token, tools)
        self._gate(purpose, est, cap)
        final: LLMResponse | None = None
        try:
            # Closed here, not at garbage collection, so an abandoned provider stream is released.
            async with contextlib.aclosing(
                self._stream(
                    messages,
                    purpose=purpose,
                    tools=tools,
                    max_output_tokens=max_output_tokens or self.settings.llm_max_output_tokens,
                    estimate=est,
                )
            ) as chunks:
                async for chunk in chunks:
                    if chunk.response is not None:
                        final = chunk.response
                    yield chunk
        finally:
            if final is None:
                await self._report(purpose, est, cap, Usage(), "", ok=False)
            else:
                await self._report(purpose, est, cap, final.usage, final.model, ok=True)

    async def embed(self, texts: Sequence[str], *, task: EmbedTask) -> list[list[float]]:
        """Batched, concurrent within pacing, every vector L2-normalized."""
        if not texts:
            return []
        if task == "query" and len(texts) == 1:
            return [await self._query_vector(texts[0])]
        return await self._embed(texts, task)

    async def _query_vector(self, text: str) -> list[float]:
        """A repeated search skips the provider: it's faster, and saves quota."""
        self.ensure_ready()
        s = self.settings
        digest = hashlib.sha256(" ".join(text.lower().split()).encode()).hexdigest()
        key = self.cache.key("emb", s.llm_embed_model, s.llm_embed_dim, digest)
        cached: list[float] | None = await self.cache.get_json(key)
        if cached is not None:
            return cached
        vec = (await self._embed([text], "query"))[0]
        await self.cache.set_json(key, vec, s.llm_query_embed_ttl_s, local=True)
        return vec

    async def _embed(self, texts: Sequence[str], task: EmbedTask) -> list[list[float]]:
        s = self.settings
        batches = [
            list(texts[i : i + s.llm_embed_batch]) for i in range(0, len(texts), s.llm_embed_batch)
        ]
        cap = s.budget_for(Purpose.EMBEDDING)
        estimates = [sum(estimate_text(t, s.llm_chars_per_token) for t in b) for b in batches]
        for est in estimates:
            self._gate(Purpose.EMBEDDING, est, cap)
        sem = asyncio.Semaphore(max(1, s.llm_embed_concurrency))
        tasks: list[asyncio.Task[list[list[float]]]] = []
        errors: list[Exception] = []
        # Batches whose provider call is over. They are never cancelled from here, so that they
        # can finish writing their usage record.
        reporting: set[asyncio.Task[Any] | None] = set()

        def fail(exc: Exception) -> None:
            """Note the error and stop the other batches, before any of them starts a call."""
            errors.append(exc)
            reporting.add(asyncio.current_task())
            for t in tasks:
                if t not in reporting:
                    t.cancel()

        async def one(batch: list[str], est: int) -> list[list[float]]:
            async with sem:
                if task == "document":
                    await self.doc_pacer.acquire(len(batch))
                try:
                    vecs, usage = await self._embed_batch(batch, task)
                except BaseException as exc:  # a cancelled call was still made
                    if isinstance(exc, Exception):
                        fail(exc)
                    reporting.add(asyncio.current_task())
                    await self._report(Purpose.EMBEDDING, est, cap, Usage(), "", ok=False)
                    raise
                reporting.add(asyncio.current_task())
                await self._report(Purpose.EMBEDDING, est, cap, usage, "", ok=True)
                return [l2_normalize(v) for v in vecs]

        async def guarded(batch: list[str], est: int) -> list[list[float]]:
            try:
                return await one(batch, est)
            except Exception as exc:
                fail(exc)
                raise

        tasks += [
            asyncio.create_task(guarded(b, e)) for b, e in zip(batches, estimates, strict=True)
        ]
        # Waits for every batch, and cancels them all if the caller is cancelled.
        results = await asyncio.gather(*tasks, return_exceptions=True)
        if errors:
            raise errors[0]  # the first failure, not the cancellations that followed it
        vectors: list[list[float]] = []
        for result in results:
            if isinstance(result, BaseException):
                raise result
            vectors += result
        return vectors

    async def _generate(
        self,
        messages: Sequence[Message],
        *,
        purpose: Purpose,
        tools: Sequence[ToolSpec],
        json_schema: dict[str, Any] | None,
        max_output_tokens: int,
        estimate: int,
    ) -> LLMResponse:
        raise NotImplementedError

    def _stream(
        self,
        messages: Sequence[Message],
        *,
        purpose: Purpose,
        tools: Sequence[ToolSpec],
        max_output_tokens: int,
        estimate: int,
    ) -> AsyncGenerator[StreamChunk]:
        raise NotImplementedError

    async def _embed_batch(
        self, texts: list[str], task: EmbedTask
    ) -> tuple[list[list[float]], Usage]:
        raise NotImplementedError
