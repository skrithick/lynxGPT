"""Answers from a corpus that cite their sources, follow-ups included, and a cache of them."""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import aclosing
from dataclasses import asdict, dataclass
from datetime import UTC, date, tzinfo

from lynxlib.cache import Cache
from lynxlib.core.clock import Clock
from lynxlib.core.errors import LLMBudgetError, LLMCallError, LynxError, UsageError
from lynxlib.core.log import get_logger
from lynxlib.core.timing import Stopwatch
from lynxlib.llm import LLMClient, LLMResponse, Message, Purpose, StreamChunk
from lynxlib.retrieval.citations import (
    Citation,
    build_context,
    cites_unknown,
    group_by_source,
    keep_cited,
)
from lynxlib.retrieval.corpus import Corpus, Hit, without_copies
from lynxlib.retrieval.history import (
    HISTORY_ANSWER_CHARS,
    HISTORY_TURNS,
    Turn,
    compact_history,
    needs_rewrite,
    tells_of_self,
)
from lynxlib.retrieval.settings import RetrievalSettings

log = get_logger("retrieval")

_REWRITE_MAX_TOKENS = 60
_SUMMARY_MAX_TOKENS = 250


@dataclass(frozen=True)
class Answer:
    text: str
    sources: tuple[Citation, ...]


@dataclass(frozen=True)
class AnswerPrompt:
    """The app's wording."""

    system: str  # how to answer from the numbered passages
    rewrite: str  # how to turn a follow-up into a search query
    no_answer: str  # the reply when nothing is found
    summary: str = ""  # how to sum up a conversation, for `Answerer.summarize`


@dataclass(frozen=True)
class _Asked:
    """A question on its way to the model, with what was found for it."""

    question: str
    earlier: str
    today: date
    key: str  # of the answer in the cache
    hits: list[Hit]
    resolved: bool  # False: a follow-up whose rewriting failed


def _from_cache(value: object) -> Answer | None:
    """The answer stored as `value`, or None if it is not one."""
    match value:
        case {"text": str(text), "sources": list(items)}:
            sources: list[Citation] = []
            for item in items:
                match item:
                    case {"source": str(source), "title": str(title), "url": str() | None as url}:
                        sources.append(Citation(source, title, url))
                    case _:
                        return None
            return Answer(text, tuple(sources))
    return None


class Answerer:
    """Answers questions from `corpus`.

    `extra_hits` adds passages that similarity search would miss, such as the newest items; they
    come before the search's own. It is given the question as asked, or with
    `extra_hits_take_query` the query that is searched for, which for a follow-up is the
    rewritten one. Days are those of `tz`.
    With `retry_empty` a reply without text is asked for once more before it is an error.
    The last `history_turns` of a conversation are read, their answers cut to
    `history_answer_chars`. With `personal`, a question about the one who asks ("my fees") is
    rewritten before the search too, and so is every one after they said something of themselves.
    Neither `extra_hits` nor `extra_hits_take_query` is in the cache key: answerers of one corpus
    that differ in either need different corpus names or prompts.
    """

    def __init__(
        self,
        corpus: Corpus,
        llm: LLMClient,
        cache: Cache,
        clock: Clock,
        *,
        prompt: AnswerPrompt,
        settings: RetrievalSettings,
        extra_hits: Callable[[str], Awaitable[list[Hit]]] | None = None,
        extra_hits_take_query: bool = False,
        extra_hits_at_once: bool = False,
        retry_empty: bool = False,
        tz: tzinfo = UTC,
        history_turns: int = HISTORY_TURNS,
        history_answer_chars: int = HISTORY_ANSWER_CHARS,
        personal: bool = False,
    ) -> None:
        self._corpus = corpus
        self._llm = llm
        self._cache = cache
        self._clock = clock
        self._prompt = prompt
        self._settings = settings
        self._extra_hits = extra_hits
        self._extra_hits_take_query = extra_hits_take_query
        self._extra_hits_at_once = extra_hits_at_once
        self._tries = 2 if retry_empty else 1
        self._tz = tz
        self._history_turns = history_turns
        self._history_answer_chars = history_answer_chars
        self._personal = personal

    async def ask(
        self, question: str, history: Sequence[Turn] = (), *, summary: str = ""
    ) -> Answer:
        """Answer `question`, asked after the turns of `history`, oldest first, and those that
        `summary` sums up.

        Logs how long each step took, as `retrieval.timing`, without the question.
        """
        if not question.strip():
            raise UsageError("the question is empty")
        watch = Stopwatch()
        outcome = "failed"
        try:
            answer, outcome = await self._ask(question, history, summary, watch)
            return answer
        finally:
            self._log(watch, outcome)

    async def stream(
        self, question: str, history: Sequence[Turn] = (), *, summary: str = ""
    ) -> AsyncGenerator[str | Answer]:
        """`ask`, with the model's text in pieces as it is written, and the `Answer` last.

        The pieces are a preview: they cite passages by the numbers the model was given, which the
        `Answer` renumbers, so it replaces them. An answer from the cache, or one that found
        nothing, comes without pieces. The log line also has `first_ms`, the wait for the first
        piece. Close the generator if you stop early.
        """
        if not question.strip():
            raise UsageError("the question is empty")
        watch = Stopwatch()
        outcome = "failed"
        try:
            asked = await self._prepare(question, history, summary, watch)
            if not isinstance(asked, _Asked):
                answer, outcome = asked
                yield answer
                return
            with watch.step("model"):

                async def begin(
                    messages: list[Message],
                ) -> tuple[StreamChunk, AsyncGenerator[StreamChunk]]:
                    chunks = self._llm.stream(
                        messages,
                        purpose=Purpose.CHAT,
                        temperature=self._settings.rag_temperature,
                        max_output_tokens=self._settings.rag_max_output_tokens,
                    )
                    return await anext(chunks), chunks

                tries = self._tries
                while True:
                    reply: LLMResponse | None = None
                    with watch.step("first"):
                        (chunk, chunks), groups = await self._fitting(asked, begin)
                    async with aclosing(chunks):
                        while reply is None:
                            if chunk.delta:
                                yield chunk.delta
                            reply = chunk.response
                            if reply is None:
                                chunk = await anext(chunks)
                    tries -= 1
                    if reply.text.strip() or not tries:
                        break
            answer = await self._finish(asked, reply, groups)
            outcome = "answered"
            yield answer
        finally:
            self._log(watch, outcome)

    async def summarize(self, history: Sequence[Turn], *, summary: str = "") -> str:
        """The turns of `history`, and those `summary` already sums up, in a few lines, by the
        prompt's `summary`. For the caller to keep, and to pass on in place of those turns."""
        if not self._prompt.summary:
            raise UsageError("the prompt does not say how to sum up")
        if not history:
            return summary
        earlier = compact_history(
            history,
            turns=len(history),
            answer_chars=self._history_answer_chars,
            summary=summary,
        )
        reply = await self._llm.generate(
            [Message("system", self._prompt.summary), Message("user", earlier)],
            purpose=Purpose.CHAT,
            temperature=0,
            max_output_tokens=_SUMMARY_MAX_TOKENS,
        )
        text = " ".join(reply.text.split())
        if not text or reply.finish_reason == "length":  # half of it may lack what matters
            raise LLMCallError("the model returned no whole summary")
        return text

    def _log(self, watch: Stopwatch, outcome: str) -> None:
        log.info(
            "retrieval.timing",
            "Handled a question",
            corpus=self._corpus.name,
            outcome=outcome,
            **watch.fields(),
        )

    async def _ask(
        self, question: str, history: Sequence[Turn], summary: str, watch: Stopwatch
    ) -> tuple[Answer, str]:
        """The answer, and what became of the question: a word for the log."""
        asked = await self._prepare(question, history, summary, watch)
        if not isinstance(asked, _Asked):
            return asked

        async def generate(messages: list[Message]) -> LLMResponse:
            return await self._llm.generate(
                messages,
                purpose=Purpose.CHAT,
                temperature=self._settings.rag_temperature,
                max_output_tokens=self._settings.rag_max_output_tokens,
            )

        with watch.step("model"):
            reply, groups = await self._fitting(asked, generate)
            if self._tries > 1 and not reply.text.strip():
                reply, groups = await self._fitting(asked, generate)
        return await self._finish(asked, reply, groups), "answered"

    async def _prepare(
        self, question: str, history: Sequence[Turn], summary: str, watch: Stopwatch
    ) -> _Asked | tuple[Answer, str]:
        """All that comes before the model writes: what to ask it, or the answer without it and
        a word for the log."""
        earlier = compact_history(
            history,
            turns=self._history_turns,
            answer_chars=self._history_answer_chars,
            summary=summary,
        )
        if earlier:
            log.info(
                "retrieval.follow_up", "It goes on from earlier ones", corpus=self._corpus.name
            )
        # Both read once: an answer built while the content or the day changes is stored under
        # what it started from, and so is not served for the newer one.
        with watch.step("cache"):
            version = await self._corpus.version()
            today = self._clock.now().astimezone(self._tz).date()
            key = self._key(question, earlier, version, today)
            cached = _from_cache(await self._cache.get_json(key))
        if cached is not None:
            return cached, "cached"

        query: str | None = question
        if earlier and (
            needs_rewrite(question, personal=self._personal)
            or (self._personal and tells_of_self(history[-self._history_turns :], summary))
        ):
            with watch.step("rewrite"):
                query = await self._standalone(question, earlier)
        hits = await self._find(question, question if query is None else query, watch)
        if not hits:
            return Answer(self._prompt.no_answer, ()), "nothing_found"
        return _Asked(question, earlier, today, key, hits, query is not None)

    async def _finish(self, asked: _Asked, reply: LLMResponse, groups: list[list[Hit]]) -> Answer:
        """The model's whole reply as an answer, kept in the cache if it is a good one."""
        if not reply.text.strip():
            raise LLMCallError("the model returned an empty answer")
        # Each passage is described by its best hit.
        sources = [Citation(g[0].source, g[0].title or "Unknown", g[0].url) for g in groups]
        text, cited = keep_cited(reply.text, sources)
        answer = Answer(text, tuple(cited))
        # Not kept: one that cites nothing (likely "I don't know") or a passage it was not given;
        # one stopped early, by length or a filter ("" is a provider that gives no reason); and
        # one after a failed rewrite, usually a brief fault, whose search ran on the unresolved
        # follow-up.
        if (
            cited
            and not cites_unknown(reply.text, len(groups))
            and reply.finish_reason in ("", "stop")
            and asked.resolved
        ):
            await self._cache.set_json(
                asked.key, asdict(answer), self._settings.answer_cache_ttl_s, local=True
            )
        return answer

    async def _fitting[T](
        self, asked: _Asked, call: Callable[[list[Message]], Awaitable[T]]
    ) -> tuple[T, list[list[Hit]]]:
        """What `call` gives for the prompt, and the passages in it. Where they are too much for
        the chat budget, the lowest-ranked hits are left out."""
        earlier, hits = asked.earlier, asked.hits
        conversation = f"Earlier in this conversation:\n{earlier}\n\n" if earlier else ""
        kept = len(hits)
        while True:
            groups = group_by_source(hits[:kept])
            messages = [
                Message("system", self._prompt.system),
                Message(
                    "user",
                    f"Today is {asked.today:%d %B %Y}.\n\n{conversation}"
                    f"Context:\n{build_context(groups)}\n\nQuestion: {asked.question}",
                ),
            ]
            try:
                reply = await call(messages)
            except LLMBudgetError:  # raised before anything is sent
                if kept == 1:
                    raise
                kept -= 1
                continue
            if kept < len(hits):
                log.warning(
                    "retrieval.hits_dropped",
                    "Passages that do not fit the chat budget were left out",
                    dropped=len(hits) - kept,
                )
            return reply, groups

    def _key(self, question: str, earlier: str, version: int, today: date) -> str:
        # Settings are named one by one: the app's settings object also holds its secrets.
        made_from = [
            self._settings.rag_top_k,
            self._settings.rag_max_distance,
            self._settings.rag_temperature,
            self._settings.rag_max_output_tokens,
            self._llm.model_name,
            self._llm.embed_id,
            self._prompt.system,
            self._prompt.rewrite,
            " ".join(question.casefold().split()),
            earlier,
        ]
        # As a JSON list, text cannot move from one part to the next and hash the same.
        digest = hashlib.sha256(json.dumps(made_from).encode()).hexdigest()
        return self._cache.key("answer", self._corpus.name, version, today.isoformat(), digest)

    async def _find(self, question: str, query: str, watch: Stopwatch) -> list[Hit]:
        """The extra hits, then what a search finds, each passage once."""
        asked = query if self._extra_hits_take_query else question

        async def extra() -> list[Hit]:
            if not self._extra_hits:
                return []
            with watch.step("extra"):
                return await self._extra_hits(asked)

        async def found() -> list[Hit]:
            # The limits in the cache key, so that the two cannot differ.
            return await self._corpus.search(
                query,
                top_k=self._settings.rag_top_k,
                max_distance=self._settings.rag_max_distance,
                watch=watch,
            )

        if self._extra_hits_at_once:
            with watch.step("find"):
                both = await self._corpus.db.at_once(extra(), found())
        else:
            both = [await extra(), await found()]
        return without_copies([hit for hits in both for hit in hits])

    async def _standalone(self, question: str, earlier: str) -> str | None:
        """A follow-up rewritten so that search can find it on its own; None if that fails."""
        try:
            reply = await self._llm.generate(
                [
                    Message("system", self._prompt.rewrite),
                    Message("user", f"{earlier}\n\nLast question: {question}"),
                ],
                purpose=Purpose.CHAT,
                temperature=0,
                max_output_tokens=_REWRITE_MAX_TOKENS,
            )
        except LynxError:
            return None
        if reply.finish_reason == "length":  # half a query
            return None
        return " ".join(reply.text.split()) or None
