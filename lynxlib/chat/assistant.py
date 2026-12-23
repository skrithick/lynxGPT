"""The chat assistant: a manual tool loop over a streaming model, persisted as it goes."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal
from weakref import WeakValueDictionary

from lynxlib.chat import store
from lynxlib.chat.settings import ChatSettings
from lynxlib.chat.tools import run_tools
from lynxlib.core.clock import Clock
from lynxlib.core.errors import (
    LLM_UNAVAILABLE,
    LLMBudgetError,
    LLMCallError,
    LLMDisabledError,
    NotFound,
    ValidationFailed,
)
from lynxlib.core.log import get_logger
from lynxlib.db import Database
from lynxlib.documents.text import storable
from lynxlib.llm import LLMClient, LLMResponse, Message, Purpose, ToolSpec
from lynxlib.llm.budget import MESSAGE_OVERHEAD_TOKENS, estimate_messages
from lynxlib.llm.tools import Tool

log = get_logger("chat")

EventType = Literal["token", "tool_call", "tool_result", "done", "error"]
APOLOGY = "Sorry, I could not finish looking that up. Please try rephrasing your question."
# As the web layer has it, their messages can be shown. A failed model call keeps its code but not
# its words, and anything else may say how the server is set up.
_FOR_USERS = (LLMDisabledError, LLMBudgetError, ValidationFailed, NotFound)

# One turn at a time per session in this process. A lock is gone once no turn holds or awaits it.
_locks: WeakValueDictionary[uuid.UUID, asyncio.Lock] = WeakValueDictionary()


@dataclass(frozen=True, slots=True)
class ChatEvent:
    type: EventType
    data: dict[str, Any] = field(default_factory=dict)


def _units(rest: Sequence[Message]) -> list[list[Message]]:
    """Messages grouped so an assistant tool-call message stays with its tool results."""
    units: list[list[Message]] = []
    for m in rest:
        if m.role == "tool" and units and units[-1][0].tool_calls:
            units[-1].append(m)
        else:
            units.append([m])
    return units


def trim_history(
    messages: Sequence[Message],
    budget: int,
    chars_per_token: float,
    tools: Sequence[ToolSpec] = (),
) -> list[Message]:
    """Drop the oldest units until the estimate fits; keeps the system prompt, the last user
    message and everything after it."""
    system, units = messages[0], _units(messages[1:])
    keep_from = max((i for i, u in enumerate(units) if u[0].role == "user"), default=0)
    droppable, keep = units[:keep_from], units[keep_from:]

    def flat() -> list[Message]:
        return [system, *(m for u in [*droppable, *keep] for m in u)]

    while droppable and estimate_messages(flat(), chars_per_token, tools) > budget:
        droppable.pop(0)
    return flat()


def _failure(exc: Exception, session_id: uuid.UUID) -> ChatEvent:
    if isinstance(exc, LLMCallError):
        log.warning(
            "chat.llm_failed",
            "The model call failed",
            session_id=str(session_id),
            error=exc.message,
        )
        return ChatEvent("error", {"code": exc.code, "message": LLM_UNAVAILABLE})
    if isinstance(exc, _FOR_USERS):
        return ChatEvent("error", {"code": exc.code, "message": exc.message})
    log.error("chat.failed", "Chat turn failed", session_id=str(session_id), error=repr(exc))
    return ChatEvent("error", {"code": "internal", "message": "The assistant failed."})


class _Turn:
    """One question and what has been answered so far, saved once, question first.

    It holds the session's lock and releases it when the save is over.
    """

    def __init__(
        self,
        db: Database,
        clock: Clock,
        session_id: uuid.UUID,
        question: str,
        lock: asyncio.Lock,
    ) -> None:
        self.db = db
        self.clock = clock
        self.session_id = session_id
        self.question = question
        self.reply = ""
        self.tool_events: list[dict[str, Any]] = []
        self.saving = False
        self._lock = lock
        self._asked = False
        self._asking: asyncio.Task[Any] | None = None
        self._message_id = 0
        self._error: Exception | None = None

    async def _append_question(self) -> None:
        await store.append_message(
            self.db, self.session_id, "user", self.question, self.clock.now()
        )

    async def ask(self) -> None:
        """Save the question without making the first token wait for it."""
        self._asking = await self.db.background(self._append_question())
        self._asked = True

    async def _store(self, status: str) -> None:
        try:
            if not self._asked:
                await self._append_question()
            elif self._asking is not None:
                await asyncio.wait([self._asking])
                self._asking.result()  # no reply without its question
            self._message_id = await store.append_message(
                self.db,
                self.session_id,
                "assistant",
                self.reply,
                self.clock.now(),
                tool_events=self.tool_events,
                status=status,
            )
        except Exception as exc:
            # logged here too: a caller that was cancelled never sees it
            log.warning("chat.save_failed", "Could not save a turn", error=repr(exc))
            self._error = exc
        finally:
            self._lock.release()

    async def save(self, status: str) -> int:
        """Save the turn and return the reply's id.

        The save runs as a task of its own: cancelling the caller does not stop it.
        """
        self.saving = True
        task = await self.db.background(self._store(status))
        if task is not None:
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                await asyncio.wait([task])
                raise
        if self._error is not None:
            raise self._error
        return self._message_id


class Assistant:
    """Answers in a stored session, calling `tools` as the model asks for them.

    `system_prompt` may use `{today}`. `apology` ends a reply for which the rounds ran out.
    """

    def __init__(
        self,
        db: Database,
        llm: LLMClient,
        clock: Clock,
        settings: ChatSettings,
        *,
        system_prompt: str,
        tools: Sequence[Tool],
        apology: str = APOLOGY,
    ) -> None:
        names = [t.spec.name for t in tools]
        if len(names) != len(set(names)):
            raise ValueError(f"two tools have one name: {names}")
        self._db = db
        self._llm = llm
        self._clock = clock
        self._settings = settings
        self._system_prompt = system_prompt
        self._tools = tuple(tools)
        self._apology = apology

    async def run(self, session_id: uuid.UUID, text: str) -> AsyncGenerator[ChatEvent]:
        """Stream one turn; what was produced is saved, even on failure.

        The session must be the caller's (`store.require_session`). The last event is "done" or
        "error". Closing the stream, or cancelling the task, saves the reply as "partial". A turn
        cancelled while it still waits for the one before it has not begun, and saves nothing.
        """
        lock = _locks.get(session_id)
        if lock is None:
            lock = _locks[session_id] = asyncio.Lock()
        await lock.acquire()
        turn = _Turn(self._db, self._clock, session_id, storable(text), lock)
        try:
            failure: ChatEvent | None = None
            try:
                async with contextlib.aclosing(self._answer(turn)) as events:
                    async for event in events:
                        yield event
            except Exception as exc:
                failure = _failure(exc, session_id)
            try:
                message_id = await turn.save("complete" if failure is None else "error")
            except Exception as exc:
                failure = _failure(exc, session_id)
            yield failure or ChatEvent("done", {"message_id": message_id, "status": "complete"})
        finally:
            if not turn.saving:
                with contextlib.suppress(Exception):  # logged; nobody is left to tell
                    await turn.save("partial")

    async def _history(self, session_id: uuid.UUID) -> list[Message]:
        s = self._settings
        rows = await store.recent_messages(
            self._db,
            session_id,
            int(s.chat_history_budget * s.llm_chars_per_token),
            s.chat_history_budget // MESSAGE_OVERHEAD_TOKENS + 1,
        )
        return [
            Message("user" if r["role"] == "user" else "assistant", r["content"])
            for r in rows
            if r["content"]  # a turn that failed at once left nothing to send
        ]

    async def _answer(self, turn: _Turn) -> AsyncGenerator[ChatEvent]:
        """The events of the tool loop; what is to be saved is collected in `turn`."""
        s = self._settings
        today = self._clock.now().date().isoformat()
        messages = [
            Message("system", self._system_prompt.replace("{today}", today)),
            *await self._history(turn.session_id),
            Message("user", turn.question),
        ]
        await turn.ask()
        specs = tuple(t.spec for t in self._tools)
        for n in range(s.chat_max_rounds):
            sent = trim_history(messages, s.chat_history_budget, s.llm_chars_per_token, specs)
            # no tools on the last round, so the model answers from what it has found so far
            offered = specs if n < s.chat_max_rounds - 1 else ()
            final: LLMResponse | None = None
            stream = self._llm.stream(sent, purpose=Purpose.CHAT, tools=offered)
            async with contextlib.aclosing(stream) as chunks:
                async for chunk in chunks:
                    if chunk.delta:
                        piece = storable(chunk.delta)
                        turn.reply += piece
                        yield ChatEvent("token", {"text": piece})
                    if chunk.response is not None:
                        final = chunk.response
            if final is None or not final.tool_calls:
                return
            calls = final.tool_calls
            messages.append(Message("assistant", storable(final.text), tool_calls=calls))
            asked = [store.storable_json({"name": c.name, "arguments": c.arguments}) for c in calls]
            for call in asked:
                yield ChatEvent("tool_call", call)
            results = await run_tools(calls, self._tools, together=self._db.engine is not None)
            for call, request, result in zip(calls, asked, results, strict=True):
                outcome = store.storable_json(
                    {"count": result.count, "ids": result.ids, "error": result.error}
                )
                turn.tool_events.append({**request, **outcome})
                content = storable(result.content)
                messages.append(Message("tool", content, tool_call_id=call.id, name=call.name))
                yield ChatEvent("tool_result", {"name": request["name"], **outcome})
        turn.reply += ("\n\n" if turn.reply else "") + self._apology
        yield ChatEvent("token", {"text": self._apology})
