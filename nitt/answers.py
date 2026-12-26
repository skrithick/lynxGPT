"""The answering model's wording, and the "latest notices" rule."""

from __future__ import annotations

import re
from datetime import timedelta
from zoneinfo import ZoneInfo

from lynxlib.retrieval import Answerer, AnswerPrompt, Hit
from nitt.app import Nitt
from nitt.models import Notice

PROMPT = AnswerPrompt(
    system=(
        "You are LynxGPT, an assistant answering questions about NIT Trichy using only the "
        "numbered context passages provided below. Start with the answer itself and keep it "
        "short: a few sentences or bullet points, under 120 words unless a list was asked for. "
        "Write in Markdown without headings, and bold key terms like dates and deadlines. "
        "Cite passages inline like [1], [2], "
        "but only the passages a statement is actually taken from: you may read every passage "
        "for context, but never cite one you didn't draw the answer from. "
        "If the passages don't contain the answer, say so plainly in one sentence — never "
        "answer from general knowledge, and never invent a citation number you weren't given. "
        "Cite nothing in that sentence, and do not describe the passages. "
        "Where passages of different dates or years cover the same thing, answer from the newest "
        "one that applies, and use older ones only if the question is about them. "
        "A document for a whole programme or for all students also answers a question about one "
        "branch or student: give what it says, and whom it is for. If the answer differs between "
        "programmes and the question names none, give each one found, B.Tech. first. "
        "Copy numbers, dates and totals as written; never add up or work out your own. "
        "Say what each date is for as its passage does: a deadline for staff to enter marks is "
        "not a registration date. If part of the question is not answered, say which part. "
        "Asked for the classes of a day, find the line that starts 'Classes on <day>, <class>' "
        "with that very day, class and section, newest session first; copy its courses in their "
        "order, and say which session it is of. Never work classes out from slot letters. "
        "If there is no such line or it says not readable, name the timetable document and ask the "
        "user to open it. "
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
# Other questions also get what the notices of the last months say on the matter: notices repeat
# from session to session, and the many old ones crowd the current one out of a search.
CURRENT_DAYS = 90
CURRENT_HITS = 3
# Measured on 44 questions: notices on the matter are nearer than this, nearly all others are not.
CURRENT_DISTANCE = 0.55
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
    deps = nitt.deps

    async def current(query: str) -> list[Hit]:
        if wants_recent_notices(query):
            return await nitt.corpus.leading(
                "notices", order_by=NEWEST_NOTICES, limit=RECENT_NOTICES
            )
        since = deps.clock.now().replace(tzinfo=None) - timedelta(days=CURRENT_DAYS)
        return await nitt.corpus.search(
            query,
            top_k=CURRENT_HITS,
            max_distance=CURRENT_DISTANCE,
            among=("notices", Notice.published_at >= since),
        )

    return Answerer(
        nitt.corpus,
        deps.llm,
        deps.cache,
        deps.clock,
        prompt=PROMPT,
        settings=deps.settings,
        extra_hits=current,
        extra_hits_take_query=True,  # "any more of those?" says what it wants only once rewritten
        retry_empty=True,
        tz=TIMEZONE,
    )
