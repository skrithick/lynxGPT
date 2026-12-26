"""Class timetables written out."""

from __future__ import annotations

import pytest

from lynxlib.retrieval.chunk import chunk_text
from nitt.timetables import spell_out

LIST = """Course
Code Course Title Credits Slot Faculty
{0}11 English (Theory) 2 C Ms. One 1234 one@nitt.edu
{0}11 English (Lab) 2  Dr. One one@nitt.edu
{0}12 Basics of Electrical and
Electronics Engineering
2 A Dr. Two
{0}13 Matrices 3 B Dr. Three
{0}14 Chemistry Lab 2  Dr. Four
"""
WEEK = """Day
1 2 3 4
Monday A B
BREAK
C
LUNCH BREAK {0}14 at LH214
Tuesday C B K
Wednesday {0}11 Lab
Thursday B
A
Friday C D
"""


def timetable(name: str) -> str:
    code = name[:4]
    return f"INSTITUTE\nTIME TABLE / {name} / I Semester \n \n{WEEK}{LIST}".replace("{0}", code)


def test_the_courses_of_each_day_are_written_out() -> None:
    electrical = "CIVI12 Basics of Electrical and Electronics Engineering"
    unread = "not readable, see the document itself"
    lines = [x for x in spell_out(timetable("CIVIL")).splitlines() if x.startswith("Classes on")]
    assert [line.removeprefix("Classes on ").split(", CIVIL / I Semester: ") for line in lines] == [
        ["Monday", f"{electrical}; CIVI13 Matrices; CIVI11 English; CIVI14 Chemistry Lab at LH214"],
        ["Tuesday", unread],  # a K left of "BREAK"
        ["Wednesday", "CIVI11 English Lab"],
        ["Thursday", f"CIVI13 Matrices; {electrical}"],
        ["Friday", unread],  # no course has slot D
    ]


def test_a_list_with_the_title_before_the_code_is_read() -> None:
    days = "".join(f"{day} A\n" for day in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday"))
    courses = "S. No. Title Code\n1.  Fluid Mechanics CEPC12 3 A  Dr. X\n"
    text = f"TIME TABLE: III Semester\n{days}{courses}"
    assert "Classes on Friday, III Semester: CEPC12 Fluid Mechanics" in spell_out(text)


def test_two_courses_in_one_slot_are_not_guessed() -> None:
    text = timetable("CIVIL").replace("CIVI13 Matrices 3 B", "CIVI13 Matrices 3 A")
    assert "Classes on Thursday, CIVIL / I Semester: not readable" in spell_out(text)


def test_each_class_is_chunked_apart() -> None:
    names = ("CIVIL", "MECHANICAL", "CHEMICAL")
    chunks = chunk_text(spell_out("".join(map(timetable, names))), max_tokens=200)
    for name in names:
        own = [c for c in chunks if c.headings == (f"TIME TABLE / {name} / I Semester",)]
        assert "Classes on Monday" in own[0].text
        others = [other[:4] for other in names if other != name]
        assert not any(f"{code}1" in c.text for c in own for code in others)


@pytest.mark.parametrize(
    "text",
    [
        "The time table is on the notice board.\nMonday is a holiday.",
        timetable("CIVIL") + "A long calendar follows.\n" * 300,
        "",
    ],
)
def test_other_text_stays_as_it_is(text: str) -> None:
    assert spell_out(text) == text


def test_slots_without_courses_only_get_a_heading() -> None:
    text = timetable("CIVIL").split("Course\n")[0]
    marked = spell_out(text)
    assert "## TIME TABLE / CIVIL / I Semester\n" in marked
    assert "Classes on" not in marked
