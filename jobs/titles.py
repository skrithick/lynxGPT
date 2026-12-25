"""What the model is told about a job's title, and the check that a title is that job's own."""

from __future__ import annotations

import re

LEVELS = (
    "Internship", "Entry level", "Senior", "Lead or principal", "Manager", "Vice president",
    "Director or above",
)  # fmt: skip
TITLE_RULE = """the name of the job, cut out of the title: only words of the title, in its \
spelling and order; never a word that is not in it, and nothing taken from the text below it. Job \
sites add things to the name after an underscore, a bar, a dash or in brackets: department, sales \
channel, business unit, product code, branch, city, hotel or shop, shift, years, date, numbers. \
Cut all of that. Keep the seniority (Senior, Lead, II, L3) and one field of work that tells the \
job apart, after a dash if it stood apart. Examples: "Personal Banker-Inbound_Branch \
Banking-Service_0466" is "Personal Banker"; "Acquisition Manager_Sales_0412_8050" is "Acquisition \
Manager"; "Relationship Manager_Old Car Finance-Sales_Kanpur" is "Relationship Manager - Old Car \
Finance"; "Area Sales Manager - Retail MFB - Sales - Salem - JM" is "Area Sales Manager - Retail"; \
"Java Developer_7-16years_Pan India" is "Java Developer"; "Manager - Cloud Engineering", "Staff \
Engineer, DevOps", "Data Engineer II (Azure)" and "Quantity Survey" stay as they are."""
LEVEL_RULE = """how senior the job is, only by the words of its title, the highest that fits: \
Internship (intern); Entry level (junior, trainee, apprentice, fresher, graduate programme); \
Senior (senior, sr); Lead or principal (lead, team leader, principal, staff engineer, architect \
only with one of these); Manager (manager, also assistant, deputy, senior, project or product \
manager; but a relationship, account, client or acquisition manager serves customers and is none); \
Vice president (AVP, VP, SVP); Director or above (director, head of, chief officer, president). \
none for every other title: Associate, Officer, Executive, Consultant, Engineer II and L3 say \
nothing, nor does "Assistant to the Director"."""

_WORD = re.compile(r"[^\W_]+(?:\+\+|#)?")


def same_title(given: str, title: str) -> bool:
    """Whether a title the model gives is this one, perhaps shortened."""
    said, own = ({w.lower() for w in _WORD.findall(t)} for t in (given, title))
    # by the shorter one: a clean title is often a part of it
    return len(said & own) >= max(1, min(len(said), len(own)) / 2)


def cut_from(given: str, title: str) -> bool:
    """Whether a clean title has only words of the title it was made from."""
    said, own = ({w.lower() for w in _WORD.findall(t)} for t in (given, title))
    return bool(said) and said <= own
