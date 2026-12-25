"""The production client, for any OpenAI-compatible endpoint.

This is the only module that talks to a model provider. API keys are secrets: nothing here logs
them or puts them in an error.
"""

from __future__ import annotations

import asyncio
import json
import re
import traceback
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from typing import Any, NoReturn, TypeVar

import httpx
import openai

from lynxlib.cache import Cache
from lynxlib.core.clock import Clock
from lynxlib.core.errors import (
    ConfigError,
    LLMAuthError,
    LLMCallError,
    LLMDisabledError,
    LLMQuotaError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from lynxlib.core.log import get_logger
from lynxlib.core.pacing import RateLimiter
from lynxlib.llm.base import GatedLLM
from lynxlib.llm.budget import estimate_text
from lynxlib.llm.keys import KeyRing
from lynxlib.llm.settings import LLMSettings
from lynxlib.llm.slots import KeySlots
from lynxlib.llm.types import (
    EmbedTask,
    LLMResponse,
    Message,
    Purpose,
    StreamChunk,
    ToolSpec,
    Usage,
    UsageSink,
)
from lynxlib.llm.wire import (
    join_tool_call_pieces,
    parse_tool_calls,
    to_wire,
    tools_wire,
)

log = get_logger("llm")
T = TypeVar("T")

_RETRY_HINT = re.compile(
    r"retry in (\d+(?:\.\d+)?)\s*s|[\"']retryDelay[\"']:\s*[\"'](\d+(?:\.\d+)?)s", re.I
)
_ERRORS: dict[str, type[LLMCallError]] = {
    "quota": LLMQuotaError,
    "rate_limit": LLMRateLimitError,
    "auth": LLMAuthError,
    "timeout": LLMTimeoutError,
}


def _status(exc: BaseException) -> int | None:
    if isinstance(exc, openai.APIStatusError):
        return exc.status_code
    if isinstance(exc, openai.APIError):  # an error sent inside a stream has only a body
        code: object = exc.code
        return code if isinstance(code, int) else None
    return None


def _error_names(exc: BaseException) -> set[str]:
    """The codes and types of the provider's parsed error, in any of the shapes it comes in."""
    if not isinstance(exc, openai.APIError):
        return set()
    names: list[object] = [exc.code, exc.type]
    for body in exc.body if isinstance(exc.body, list) else [exc.body]:
        if isinstance(body, dict):
            inner = body.get("error")
            error = inner if isinstance(inner, dict) else body
            names += [error.get("code"), error.get("type")]
    return {name for name in names if isinstance(name, str)}


def classify_error(exc: BaseException) -> str:
    """Return one of: quota, rate_limit, auth, server, timeout, other."""
    text = str(exc)
    status = _status(exc)
    if "PerDay" in text or "per day" in text.lower() or status == 402:
        return "quota"
    # A used-up paid quota answers 429 as a rate limit does; inside a stream it has no status.
    if status in (429, None) and "insufficient_quota" in _error_names(exc):
        return "quota"
    if status == 429:
        return "rate_limit"
    bad_key = "API key not valid" in text or "API_KEY_INVALID" in text
    if status in (401, 403) or (status == 400 and bad_key):
        return "auth"
    if isinstance(exc, (openai.APITimeoutError, httpx.TimeoutException, TimeoutError)):
        return "timeout"
    if isinstance(exc, (openai.APIConnectionError, httpx.TransportError)):
        return "server"
    if status is not None and status >= 500:
        return "server"
    return "other"


def retry_hint_s(exc: BaseException) -> float | None:
    """How long the provider asked us to wait, if it said."""
    m = _RETRY_HINT.search(str(exc))
    if m:
        return float(m.group(1) or m.group(2))
    if isinstance(exc, openai.APIStatusError):
        header = exc.response.headers.get("retry-after", "")
        if header.isdecimal():
            return float(header)
    return None


class OpenAIClient(GatedLLM):
    def __init__(
        self,
        settings: LLMSettings,
        sink: UsageSink | None = None,
        pacer: RateLimiter | None = None,
        clock: Clock | None = None,
        cache: Cache | None = None,
        client_factory: Callable[[str, str], Any] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        super().__init__(settings, sink, pacer, clock, cache)
        s = settings
        self.model_name = s.llm_model
        self._chat_keys = KeyRing(s.llm_api_keys, s.llm_key_cooldown_s)
        self._embed_keys = KeyRing(s.llm_embed_api_keys or s.llm_api_keys, s.llm_key_cooldown_s)
        self._embed_url = s.llm_embed_base_url or s.llm_base_url
        if self._embed_url != s.llm_base_url and not s.llm_embed_api_keys:
            raise ConfigError(
                "LLM_EMBED_BASE_URL is not LLM_BASE_URL, so LLM_EMBED_API_KEYS must be set: "
                "the chat keys are not sent to another provider"
            )
        self._client_factory = client_factory or self._new_client
        self._clients: dict[tuple[str, str], Any] = {}  # (key, base URL) -> SDK client
        self._sleep = sleep
        self._slots: KeySlots | None = None
        if s.llm_models or s.llm_key_rpm or s.llm_key_tpm or s.llm_alt_api_keys:
            self._slots = KeySlots(
                s.llm_api_keys,
                # LLM_MODEL last, for CHAT calls, where LLM_MODELS leaves it out
                list(dict.fromkeys([*s.llm_models, s.llm_model])),
                rpm=s.llm_key_rpm,
                tpm=s.llm_key_tpm,
                reset_tz=s.llm_quota_reset_tz,
                clock=self.clock,
                sleep=sleep,
                url=s.llm_base_url,
            )
            self._slots.add(
                s.llm_alt_api_keys,
                s.llm_alt_models,
                url=s.llm_alt_base_url,
                rpm=s.llm_alt_key_rpm,
                tpm=s.llm_alt_key_tpm,
            )

    def ensure_ready(self) -> None:
        self._ensure_ready_for(Purpose.CHAT)

    def _ensure_ready_for(self, purpose: Purpose) -> None:
        s = self.settings
        if not s.llm_enabled:
            raise LLMDisabledError("LLM calls are disabled (set LLM_ENABLED=true)")
        if not s.llm_model or not s.llm_embed_model:
            raise LLMDisabledError(
                "LLM_MODEL / LLM_EMBED_MODEL is not set", code="llm_unconfigured"
            )
        embed_only = purpose is Purpose.EMBEDDING and s.llm_embed_api_keys
        alt = s.llm_alt_api_keys and purpose not in (Purpose.CHAT, Purpose.EMBEDDING)
        if not (s.llm_api_keys or embed_only or alt):
            raise LLMDisabledError("LLM_API_KEYS is not set", code="llm_unconfigured")

    def prepare(self) -> None:
        """Build the SDK clients now; each loads the TLS certificates."""
        s = self.settings
        if not s.llm_enabled:
            return
        for key in s.llm_api_keys:
            self._client_for(key, s.llm_base_url)
        for key in s.llm_alt_api_keys:
            self._client_for(key, s.llm_alt_base_url)
        for key in s.llm_embed_api_keys or s.llm_api_keys:
            self._client_for(key, self._embed_url)

    async def aclose(self) -> None:
        """Close the connections of every SDK client built so far."""
        clients, self._clients = list(self._clients.values()), {}
        for client in clients:
            await client.close()

    def _new_client(self, api_key: str, base_url: str) -> openai.AsyncOpenAI:
        return openai.AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            max_retries=0,  # retries are ours, so that they can change key
            timeout=self.settings.llm_timeout_s,
        )

    def _client_for(self, key: str, base_url: str) -> Any:
        client = self._clients.get((key, base_url))
        if client is None:
            client = self._clients[key, base_url] = self._client_factory(key, base_url)
        return client

    def _fail_not_an_api(self, what: str) -> NoReturn:
        """A successful reply with no model output in it. Not quoted: it is someone's web page."""
        log.error(
            "llm.failed", "LLM call failed", call=what, kind="other", error="not an API reply"
        )
        raise LLMCallError(
            f"{what} failed: the reply is not from a model API; check LLM_BASE_URL "
            "(LLM_EMBED_BASE_URL for embeddings)"
        ) from None

    def _fail(self, what: str, kind: str, exc: Exception) -> NoReturn:
        """Raise the `LLMCallError` for `exc`, keeping API keys out of it."""
        s = self.settings
        text = str(exc)
        chain = "".join(traceback.format_exception(exc))
        cause: Exception | None = exc
        keys = {*s.llm_api_keys, *s.llm_embed_api_keys, *s.llm_alt_api_keys}
        for key in sorted(keys, key=len, reverse=True):
            text = text.replace(key, "***")
            if key in chain:  # a provider echoed a key: its error must not travel with ours
                cause = None
        log.error("llm.failed", "LLM call failed", call=what, kind=kind, error=text)
        raise _ERRORS.get(kind, LLMCallError)(f"{what} failed ({kind}): {text}") from cause

    async def _with_retries(
        self,
        what: str,
        keys: KeyRing,
        base_url: str,
        fn: Callable[[Any], Awaitable[T]],
        *,
        interactive: bool,
    ) -> T:
        """Retry transient errors with backoff, on whichever key is rested.

        A key that is out of daily quota or rejected is not tried again in this call; once every
        key is, the call fails. When someone is waiting (`interactive`), retry once without
        sleeping.
        """
        s = self.settings
        excluded: set[str] = set()
        attempt = 0
        while True:
            await self.pacer.acquire()
            key = keys.pick(excluded)
            assert key is not None  # `ensure_ready` saw a key, and we stop before excluding all
            try:
                reply = await fn(self._client_for(key, base_url))
            except json.JSONDecodeError:  # labelled as JSON, but is not
                self._fail_not_an_api(what)
            except Exception as exc:
                kind = classify_error(exc)
                if kind in ("quota", "rate_limit", "auth"):
                    keys.cool(key)
                if kind in ("quota", "auth"):
                    excluded.add(key)
                    if len(excluded) >= len(keys):
                        self._fail(what, kind, exc)
                    log.warning(
                        "llm.key_dropped",
                        "A key was refused; moving to the next key",
                        call=what,
                        kind=kind,
                        keys_dropped=len(excluded),
                    )
                    continue
                if kind == "other" or attempt >= (1 if interactive else s.llm_max_retries):
                    self._fail(what, kind, exc)
                hint = retry_hint_s(exc)
                backoff = min(s.llm_backoff_base_s * 2**attempt, s.llm_backoff_max_s)
                delay = min(hint, s.llm_backoff_max_s) if hint is not None else backoff
                if interactive:
                    delay = 0.0
                log.warning(
                    "llm.retry",
                    "Retrying LLM call after a transient error",
                    call=what,
                    kind=kind,
                    attempt=attempt + 1,
                    delay_s=delay,
                )
                attempt += 1
                if delay:
                    await self._sleep(delay)
            else:
                if isinstance(reply, str):  # the SDK returns the text of a body it cannot parse
                    self._fail_not_an_api(what)
                return reply

    def _request(
        self,
        messages: Sequence[Message],
        purpose: Purpose,
        tools: Sequence[ToolSpec],
        max_output_tokens: int,
        temperature: float | None,
    ) -> dict[str, Any]:
        s = self.settings
        kw: dict[str, Any] = {
            "model": s.llm_model,
            "messages": to_wire(messages),
            s.llm_max_tokens_param: max_output_tokens,
        }
        chat = purpose is Purpose.CHAT
        effort = s.llm_chat_reasoning_effort if chat else s.llm_reasoning_effort
        if effort:
            kw["reasoning_effort"] = effort
        if temperature is not None:
            kw["temperature"] = temperature
        if chat:
            kw["timeout"] = s.llm_interactive_timeout_s
        if tools:
            kw["tools"] = tools_wire(tools)
        return kw

    async def _with_slots(
        self, slots: KeySlots, purpose: Purpose, request: dict[str, Any], tokens: int
    ) -> Any:
        """`_with_retries` for slot mode: each try goes to the key and model free soonest.

        A spent, refused or unknown one is left for another. Server errors and timeouts are tried
        `llm_max_retries` times more; rate limits until the slot is spent. When someone is
        waiting, one retry of those, no wait for the pace, none longer than the interactive
        timeout, and only `llm_model`: answers must not vary with the slot that happens to be free.
        """
        s = self.settings
        what = purpose.value
        interactive = purpose is Purpose.CHAT
        max_wait = s.llm_interactive_timeout_s if interactive else None
        models = [s.llm_model]
        if not interactive:
            models = [*(s.llm_models or models), *s.llm_alt_models]
        error: LLMCallError | None = None
        failures = passing = 0  # rate limits and passing errors; the passing ones alone
        while True:
            await self.pacer.acquire()
            slot = await slots.reserve(
                tokens, error, max_wait, models=models, paced=not interactive
            )
            started = slots.now()
            try:
                client = self._client_for(slot.key, slot.url)
                call = {**request, "model": slot.model}
                if slot.url != s.llm_base_url:
                    call.pop("reasoning_effort", None)
                    call["extra_body"] = s.llm_alt_extra_body
                reply = await client.chat.completions.create(**call)
            except json.JSONDecodeError:  # labelled as JSON, but is not
                self._fail_not_an_api(what)
            except Exception as exc:
                kind = classify_error(exc)
                status, hint = _status(exc), retry_hint_s(exc)
                try:
                    self._fail(what, kind, exc)
                except LLMCallError as failed:
                    error = failed
            else:
                if isinstance(reply, str):
                    self._fail_not_an_api(what)
                slot.strikes = 0
                return reply
            if kind == "quota":
                slots.spend(slot)
            elif kind == "auth":
                slots.drop_key(slot)
            elif status == 404:
                slots.drop_model(slot)
            elif kind in ("rate_limit", "server", "timeout"):
                failures += 1
                if kind == "rate_limit":
                    slots.rate_limited(slot, hint, started)
                else:
                    passing += 1
                    if passing > s.llm_max_retries:
                        raise error
                    if not interactive:
                        backoff = s.llm_backoff_base_s * 2 ** (passing - 1)
                        slots.delay(slot, min(backoff, s.llm_backoff_max_s))
                if interactive and failures > 1:
                    raise error
            else:
                raise error

    async def _create(self, purpose: Purpose, request: dict[str, Any], tokens: int) -> Any:
        if self._slots is not None:
            return await self._with_slots(self._slots, purpose, request, tokens)
        return await self._with_retries(
            purpose.value,
            self._chat_keys,
            self.settings.llm_base_url,
            lambda client: client.chat.completions.create(**request),
            interactive=purpose is Purpose.CHAT,
        )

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
        request = self._request(messages, purpose, tools, max_output_tokens, temperature)
        if json_schema is not None:
            request["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "output", "schema": json_schema},
            }
        resp = await self._create(purpose, request, estimate)
        message = resp.choices[0].message if resp.choices else None
        calls = [
            tc.model_dump(exclude_unset=True, warnings=False)
            for tc in (message and message.tool_calls) or []
        ]
        return LLMResponse(
            text=(message and message.content) or "",
            tool_calls=parse_tool_calls(calls),
            usage=_usage(resp.usage, estimate),
            model=resp.model or "",
            finish_reason=(resp.choices and resp.choices[0].finish_reason) or "",
        )

    async def _stream(
        self,
        messages: Sequence[Message],
        *,
        purpose: Purpose,
        tools: Sequence[ToolSpec],
        max_output_tokens: int,
        estimate: int,
    ) -> AsyncGenerator[StreamChunk]:
        temperature = self.settings.llm_temperature
        request = self._request(messages, purpose, tools, max_output_tokens, temperature)
        request["stream"] = True
        request["stream_options"] = {"include_usage": True}
        stream = await self._create(purpose, request, estimate)
        text: list[str] = []
        pieces: list[dict[str, Any]] = []
        usage = None
        model = finish_reason = ""
        received = False
        async with stream:
            chunks = aiter(stream)
            while True:
                # Only the read is guarded: part of the reply is out, so there is no retry.
                try:
                    chunk = await anext(chunks)
                except StopAsyncIteration:
                    break
                except Exception as exc:
                    self._fail(purpose.value, classify_error(exc), exc)
                received = True
                model = chunk.model or model
                usage = chunk.usage or usage
                choice = chunk.choices[0] if chunk.choices else None
                finish_reason = (choice and choice.finish_reason) or finish_reason
                delta = choice.delta if choice else None
                if delta is None:
                    continue
                pieces += [
                    tc.model_dump(exclude_unset=True, warnings=False)
                    for tc in delta.tool_calls or []
                ]
                if delta.content:
                    text.append(delta.content)
                    yield StreamChunk(delta=delta.content)
        if not received:  # a web page holds no events, so it reads as an empty stream
            self._fail_not_an_api(purpose.value)
        yield StreamChunk(
            response=LLMResponse(
                text="".join(text),
                tool_calls=join_tool_call_pieces(pieces),
                usage=_usage(usage, estimate),
                model=model,
                finish_reason=finish_reason,
            )
        )

    async def _embed_batch(
        self, texts: list[str], task: EmbedTask
    ) -> tuple[list[list[float]], Usage]:
        s = self.settings
        query = task == "query"
        # No task type: the endpoint refuses fields it does not know.
        request: dict[str, Any] = {
            "model": s.llm_embed_model,
            "input": texts,
            "dimensions": s.llm_embed_dim,
            "encoding_format": "float",  # the SDK would otherwise ask for base64
        }
        if query:
            request["timeout"] = s.llm_query_embed_timeout_s
        resp = await self._with_retries(
            "embedding",
            self._embed_keys,
            self._embed_url,
            lambda client: client.embeddings.create(**request),
            interactive=query,
        )
        data = resp.data or []
        if len(data) != len(texts):
            message = f"embedding returned {len(data)} vectors for {len(texts)} texts"
            log.error(
                "llm.failed", "LLM call failed", call="embedding", kind="other", error=message
            )
            raise LLMCallError(message)
        # An index of 0 may be left out, as protobuf-backed endpoints do with default values.
        ordered = sorted(data, key=lambda d: d.index or 0)
        estimate = sum(estimate_text(t, s.llm_chars_per_token) for t in texts)
        return [list(d.embedding) for d in ordered], _usage(resp.usage, estimate)


def _usage(reported: Any, estimate: int) -> Usage:
    """The provider's token counts; the input estimate stands in when it sends none."""
    return Usage(
        getattr(reported, "prompt_tokens", None) or estimate,
        getattr(reported, "completion_tokens", None) or 0,
    )
