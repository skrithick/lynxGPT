"""The answering model's wording, and the "latest notices" rule."""

from __future__ import annotations

import re
from datetime import timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, or_

from lynxlib.retrieval import Answerer, AnswerPrompt, Hit
from nitt.app import Nitt
from nitt.models import Notice, SitePage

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
        "For rules, that is the newest regulations of the student's own programme, unless a batch "
        "or year is named; say which year's regulations they are. The newest call a retest of a "
        "missed test a compensation assessment, a reassessment a supplementary examination, an "
        "arrear a backlog, condonation a relaxation, and a faculty adviser an academic mentor. "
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
# So it is with regulations: each batch keeps its own, and those of ten years say much the same. The
# ones in force are named "Regulations_<programme>_<year>.pdf", and no older one is.
_REGULATIONS = "/academics/rules/Regulations_"
# By the <programme> of those names, how a question speaks of it.
_PROGRAMMES = {
    "B.Tech.": re.compile(r"\bB\.? ?Tech\b", re.I),
    "B.Arch.": re.compile(r"\bB\.? ?Arch\b", re.I),
    "B.Sc.": re.compile(r"\bB\.? ?(Sc|Ed)\b", re.I),
    "PG_": re.compile(r"\b(M\.? ?(Tech|Arch|Sc)|MCA|MBA|M\.?A|PG|post ?graduate)\b", re.I),
    "M.S.": re.compile(r"\bM\.?S\b"),
    "Ph.D.": re.compile(r"\bPh\.? ?D\b", re.I),
}
REGULATION_HITS = 3
REGULATION_DISTANCE = 0.6  # measured on 52 questions; the rule asked for was within it
# What the regulations in force have renamed. Asked in the old words, a search finds the old rules.
_RENAMED = (
    (
        re.compile(r"\bre-?tests?\b|\bcycle tests?\b|\bmiss\w* .*\btests?\b", re.I),
        "compensation assessment",
    ),
    (
        re.compile(r"\bre-?assessments?\b|\bre-?exams?\b", re.I),
        "supplementary examination",
    ),
    (re.compile(r"\bcondon\w+", re.I), "relaxation of attendance"),
    (re.compile(r"\bfaculty advis[eo]rs?\b", re.I), "academic mentor"),
    (re.compile(r"\b(gap|drop) (year|semester)s?\b", re.I), "temporary break of study"),
    (re.compile(r"\barrears?\b", re.I), "backlog courses, supplementary examination"),
)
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


def in_present_terms(question: str) -> str:
    """The question, with what the regulations in force call the things it names."""
    terms = [term for pattern, term in _RENAMED if pattern.search(question)]
    return f"{question} ({', '.join(terms)})" if terms else question


def regulations_for(question: str) -> ColumnElement[bool]:
    """The regulations in force: of the programmes the question names, or else of all. Those of the
    others say nearly the same, and would take the place of the right ones."""
    named = [name for name, pattern in _PROGRAMMES.items() if pattern.search(question)]
    return or_(
        *(SitePage.url.contains(_REGULATIONS + name, autoescape=True) for name in named or [""])
    )


def build_answerer(nitt: Nitt) -> Answerer:
    """Answers from the notices and site pages, dated as in India."""
    deps = nitt.deps

    async def current(query: str) -> list[Hit]:
        if wants_recent_notices(query):
            return await nitt.corpus.leading(
                "notices", order_by=NEWEST_NOTICES, limit=RECENT_NOTICES
            )
        since = deps.clock.now().replace(tzinfo=None) - timedelta(days=CURRENT_DAYS)
        notices, rules = await deps.db.at_once(
            nitt.corpus.search(
                query,
                top_k=CURRENT_HITS,
                max_distance=CURRENT_DISTANCE,
                among=("notices", Notice.published_at >= since),
            ),
            nitt.corpus.search(
                in_present_terms(query),
                top_k=REGULATION_HITS,
                max_distance=REGULATION_DISTANCE,
                among=("site_pages", regulations_for(query)),
            ),
        )
        return [*notices, *rules]

    return Answerer(
        nitt.corpus,
        deps.llm,
        deps.cache,
        deps.clock,
        prompt=PROMPT,
        settings=deps.settings,
        extra_hits=current,
        extra_hits_take_query=True,  # "any more of those?" says what it wants only once rewritten
        extra_hits_at_once=True,
        retry_empty=True,
        tz=TIMEZONE,
    )
