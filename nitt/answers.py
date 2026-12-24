"""The answering model's wording, and the "latest notices" rule."""

from __future__ import annotations

import re
from zoneinfo import ZoneInfo

from lynxlib.retrieval import Answerer, AnswerPrompt, Hit
from nitt.app import Nitt
from nitt.models import Notice

# The earlier backend's three texts, word for word.
PROMPT = AnswerPrompt(
    system=(
        "You are LinksGPT, an assistant answering questions about NIT Trichy using only the "
        "numbered context passages provided below. Format your answer in Markdown: use short "
        "paragraphs, bullet points when listing multiple items (notices, dates, deadlines), "
        "and bold key terms like dates and deadlines. Cite passages inline like [1], [2], "
        "but only the passages a statement is actually taken from: you may read every passage "
        "for context, but never cite one you didn't draw the answer from. "
        "If the passages don't contain the answer, say so plainly in one sentence — never "
        "answer from general knowledge, and never invent a citation number you weren't given. "
        'Passages starting with "Notice, issued <date>" are official NIT Trichy notices or '
        "circulars; refer to them by title, without that label. When asked for recent or latest "
        "notices, list them strictly newest first by date, each with its date."
    ),
    rewrite=(
        "Rewrite the user's last question as one standalone search query about NIT Trichy, using "
        "the conversation only to resolve what it refers to. Reply with the query only."
    ),
    no_answer="I don't have enough information to answer that.",
)

# "latest notices", "any new circulars?": answered from the newest notices, not similarity alone.
RECENT_NOTICES = 8
_RECENCY = re.compile(
    r"\b(latest|recent(ly)?|new(est)?|current|upcoming|this (week|month)|today)\b", re.I
)
_NOTICE = re.compile(r"\b(notices?|circulars?|announcements?|notifications?)\b", re.I)

# By issue date, undated ones last.
NEWEST_NOTICES = (
    Notice.published_at.desc().nulls_last(),
    Notice.first_seen_at.desc(),
    Notice.id.desc(),
)
TIMEZONE = ZoneInfo("Asia/Kolkata")


def wants_recent_notices(question: str) -> bool:
    """Whether to add the newest notices to what a search finds."""
    return bool(_RECENCY.search(question) and _NOTICE.search(question))


def build_answerer(nitt: Nitt) -> Answerer:
    """Answers from the notices and site pages, dated as in India."""

    async def newest(query: str) -> list[Hit]:
        if not wants_recent_notices(query):
            return []
        return await nitt.corpus.leading("notices", order_by=NEWEST_NOTICES, limit=RECENT_NOTICES)

    deps = nitt.deps
    return Answerer(
        nitt.corpus,
        deps.llm,
        deps.cache,
        deps.clock,
        prompt=PROMPT,
        settings=deps.settings,
        extra_hits=newest,
        extra_hits_take_query=True,  # "any more of those?" says what it wants only once rewritten
        tz=TIMEZONE,
    )
