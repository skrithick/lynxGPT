"""Shared gate logic: enabled -> configured -> budget -> call -> usage."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import math
import time
import weakref
from collections.abc import AsyncGenerator, Sequence
from typing import Any

from lynxlib.cache import Cache
from lynxlib.core.clock import Clock, SystemClock
from lynxlib.core.errors import LLMBudgetError
from lynxlib.core.log import get_logger
from lynxlib.core.pacing import RateLimiter
from lynxlib.llm.budget import estimate_messages, estimate_text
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
        self._embedding: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        # Providers count every document against their quota, not every request.
        self.doc_pacer = RateLimiter(settings.llm_embed_docs_per_minute, burst=1)

    @property
    def embed_id(self) -> str:
        """Names the vector space: only vectors with the same id may be compared. Searches may use
        another model of the same space, so it is the documents' model that names it."""
        return f"{self.settings.llm_embed_model}/{self.settings.llm_embed_dim}"

    def ensure_ready(self, purpose: Purpose = Purpose.CHAT) -> None:
        """Raise `LLMDisabledError` if calls are off or keys/model are missing. Embeddings have
        their own: ask for `Purpose.EMBEDDING` before work that embeds."""

    def prepare(self) -> None:
        """Do any slow setup now, so the first real call doesn't pay for it."""

    async def aclose(self) -> None:
        """Release what the client holds open; safe to call when it holds nothing."""

    def _gate(self, purpose: Purpose, estimate: int, budget: int) -> None:
        self.ensure_ready(purpose)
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
        self,
        purpose: Purpose,
        estimate: int,
        budget: int,
        usage: Usage,
        model: str,
        ok: bool,
        started: float,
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
                cost=usage.cost,
                seconds=time.monotonic() - started,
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
        temperature: float | None = None,
    ) -> LLMResponse:
        cap = budget if budget is not None else self.settings.budget_for(purpose)
        est = estimate_messages(messages, self.settings.llm_chars_per_token, tools, json_schema)
        self._gate(purpose, est, cap)
        started = time.monotonic()
        try:
            resp = await self._generate(
                messages,
                purpose=purpose,
                tools=tools,
                json_schema=json_schema,
                max_output_tokens=max_output_tokens or self.settings.llm_max_output_tokens,
                temperature=self.settings.llm_temperature if temperature is None else temperature,
                estimate=est,
            )
        except Exception:
            await self._report(purpose, est, cap, Usage(), "", ok=False, started=started)
            raise
        await self._report(purpose, est, cap, resp.usage, resp.model, ok=True, started=started)
        return resp

    async def stream(
        self,
        messages: Sequence[Message],
        *,
        purpose: Purpose,
        tools: Sequence[ToolSpec] = (),
        budget: int | None = None,
        max_output_tokens: int | None = None,
        temperature: float | None = None,
    ) -> AsyncGenerator[StreamChunk]:
        cap = budget if budget is not None else self.settings.budget_for(purpose)
        est = estimate_messages(messages, self.settings.llm_chars_per_token, tools)
        self._gate(purpose, est, cap)
        started = time.monotonic()
        final: LLMResponse | None = None
        given = {} if temperature is None else {"temperature": temperature}
        try:
            # Closed here, not at garbage collection, so an abandoned provider stream is released.
            async with contextlib.aclosing(
                self._stream(
                    messages,
                    purpose=purpose,
                    tools=tools,
                    max_output_tokens=max_output_tokens or self.settings.llm_max_output_tokens,
                    estimate=est,
                    **given,
                )
            ) as chunks:
                async for chunk in chunks:
                    if chunk.response is not None:
                        final = chunk.response
                    yield chunk
        finally:
            if final is None:
                await self._report(purpose, est, cap, Usage(), "", ok=False, started=started)
            else:
                await self._report(
                    purpose, est, cap, final.usage, final.model, ok=True, started=started
                )

    async def embed(self, texts: Sequence[str], *, task: EmbedTask) -> list[list[float]]:
        """Batched, concurrent within pacing, every vector L2-normalized."""
        if not texts:
            return []
        if task == "query" and len(texts) == 1:
            return [await self._query_vector(texts[0])]
        return await self._embed(texts, task)

    async def _query_vector(self, text: str) -> list[float]:
        """A repeated search skips the provider: it's faster, and saves quota."""
        self.ensure_ready(Purpose.EMBEDDING)
        s = self.settings
        digest = hashlib.sha256(" ".join(text.lower().split()).encode()).hexdigest()
        key = self.cache.key("emb", s.llm_embed_query_model, s.llm_embed_dim, digest)
        # Searches for one text at the same time wait for the first one's vector.
        async with self._embedding.setdefault(key, asyncio.Lock()):
            cached: list[float] | None = await self.cache.get_json(key)
            if cached is not None:
                return cached
            vec = (await self._embed([text], "query"))[0]
            await self.cache.set_json(key, vec, s.llm_query_embed_ttl_s, local=True)
            return vec

    async def _embed(self, texts: Sequence[str], task: EmbedTask) -> list[list[float]]:
        s = self.settings
        cap = s.budget_for(Purpose.EMBEDDING)
        batches: list[list[str]] = []
        estimates: list[int] = []  # one per batch
        # A batch closes at the count or the budget. Every text is gated here, before any call.
        for text in texts:
            est = estimate_text(text, s.llm_chars_per_token)
            self._gate(Purpose.EMBEDDING, est, cap)
            if not batches or len(batches[-1]) >= s.llm_embed_batch or estimates[-1] + est > cap:
                batches.append([])
                estimates.append(0)
            batches[-1].append(text)
            estimates[-1] += est
        model = s.llm_embed_query_model if task == "query" else s.llm_embed_model
        sem = asyncio.Semaphore(max(1, s.llm_embed_concurrency))

        async def one(batch: list[str], est: int) -> list[list[float]]:
            async with sem:
                if task == "document":
                    await self.doc_pacer.acquire(len(batch))
                # A failed batch frees its slot before the group cancels the rest: yield, so a
                # batch that was waiting is cancelled here instead of starting its call.
                await asyncio.sleep(0)
                started = time.monotonic()
                try:
                    vecs, usage = await self._embed_batch(batch, task)
                except Exception:
                    await self._report(
                        Purpose.EMBEDDING, est, cap, Usage(), model, ok=False, started=started
                    )
                    raise
                await self._report(
                    Purpose.EMBEDDING, est, cap, usage, model, ok=True, started=started
                )
                return [l2_normalize(v) for v in vecs]

        try:
            # A failed batch, or a cancelled caller, cancels the rest and waits for them.
            async with asyncio.TaskGroup() as group:
                tasks = [
                    group.create_task(one(b, e)) for b, e in zip(batches, estimates, strict=True)
                ]
        except BaseExceptionGroup as failed:
            error = failed.exceptions[0]
        else:
            return [v for t in tasks for v in t.result()]
        # Raised out here: inside the handler the group would replace the error's own context.
        raise error  # the caller sees the provider's own error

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
        raise NotImplementedError

    def _stream(
        self,
        messages: Sequence[Message],
        *,
        purpose: Purpose,
        tools: Sequence[ToolSpec],
        max_output_tokens: int,
        estimate: int,
        temperature: float | None = None,  # None: the `llm_temperature` setting
    ) -> AsyncGenerator[StreamChunk]:
        raise NotImplementedError

    async def _embed_batch(
        self, texts: list[str], task: EmbedTask
    ) -> tuple[list[list[float]], Usage]:
        raise NotImplementedError
