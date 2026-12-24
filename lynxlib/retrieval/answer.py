"""Answers from a corpus that cite their sources, follow-ups included, and a cache of them."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, tzinfo

from lynxlib.cache import Cache
from lynxlib.core.clock import Clock
from lynxlib.core.errors import LLMBudgetError, LLMCallError, LynxError, UsageError
from lynxlib.core.log import get_logger
from lynxlib.core.timing import Stopwatch
from lynxlib.llm import LLMClient, LLMResponse, Message, Purpose
from lynxlib.retrieval.citations import (
    Citation,
    build_context,
    cites_unknown,
    group_by_source,
    keep_cited,
)
from lynxlib.retrieval.corpus import Corpus, Hit
from lynxlib.retrieval.history import Turn, compact_history, needs_rewrite
from lynxlib.retrieval.settings import RetrievalSettings

log = get_logger("retrieval")

_REWRITE_MAX_TOKENS = 60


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
        tz: tzinfo = UTC,
    ) -> None:
        self._corpus = corpus
        self._llm = llm
        self._cache = cache
        self._clock = clock
        self._prompt = prompt
        self._settings = settings
        self._extra_hits = extra_hits
        self._extra_hits_take_query = extra_hits_take_query
        self._tz = tz

    async def ask(self, question: str, history: Sequence[Turn] = ()) -> Answer:
        """Answer `question`, asked after the turns of `history`, oldest first.

        Logs how long each step took, as `retrieval.timing`, without the question.
        """
        if not question.strip():
            raise UsageError("the question is empty")
        watch = Stopwatch()
        outcome = "failed"
        try:
            answer, outcome = await self._ask(question, history, watch)
            return answer
        finally:
            log.info(
                "retrieval.timing",
                "Handled a question",
                corpus=self._corpus.name,
                outcome=outcome,
                **watch.fields(),
            )

    async def _ask(
        self, question: str, history: Sequence[Turn], watch: Stopwatch
    ) -> tuple[Answer, str]:
        """The answer, and what became of the question: a word for the log."""
        earlier = compact_history(history)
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
        if earlier and needs_rewrite(question):
            with watch.step("rewrite"):
                query = await self._standalone(question, earlier)
        hits = await self._find(question, question if query is None else query, watch)
        if not hits:
            return Answer(self._prompt.no_answer, ()), "nothing_found"
        with watch.step("model"):
            reply, groups = await self._generate(question, earlier, today, hits)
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
            and query is not None
        ):
            await self._cache.set_json(
                key, asdict(answer), self._settings.answer_cache_ttl_s, local=True
            )
        return answer, "answered"

    async def _generate(
        self, question: str, earlier: str, today: date, hits: list[Hit]
    ) -> tuple[LLMResponse, list[list[Hit]]]:
        """The model's reply, and the passages it was given. Where they are too much for the
        chat budget, the lowest-ranked hits are left out."""
        conversation = f"Earlier in this conversation:\n{earlier}\n\n" if earlier else ""
        kept = len(hits)
        while True:
            groups = group_by_source(hits[:kept])
            try:
                reply = await self._llm.generate(
                    [
                        Message("system", self._prompt.system),
                        Message(
                            "user",
                            f"Today is {today:%d %B %Y}.\n\n{conversation}"
                            f"Context:\n{build_context(groups)}\n\nQuestion: {question}",
                        ),
                    ],
                    purpose=Purpose.CHAT,
                    temperature=self._settings.rag_temperature,
                    max_output_tokens=self._settings.rag_max_output_tokens,
                )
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
        """The extra hits, then what a search finds, each chunk once."""
        asked = query if self._extra_hits_take_query else question
        extra: list[Hit] = []
        if self._extra_hits:
            with watch.step("extra"):
                extra = await self._extra_hits(asked)
        # The limits in the cache key, so that the two cannot differ.
        found = await self._corpus.search(
            query,
            top_k=self._settings.rag_top_k,
            max_distance=self._settings.rag_max_distance,
            watch=watch,
        )
        unique: dict[tuple[str, int, int], Hit] = {}
        for hit in [*extra, *found]:
            unique.setdefault((hit.source, hit.item_id, hit.chunk_index), hit)
        return list(unique.values())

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
