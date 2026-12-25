"""What the model says of a posting is kept only where the posting has the words for it."""

from __future__ import annotations

from typing import Any

import pytest

from jobs.facts import checked


def fact(key: str, value: object, text: str) -> Any:
    column = {
        "cgpa": "cgpa_min", "marks": "marks_min", "batch": "grad_years",
        "walk_in_interview": "walk_in", "for_women": "women", "apply_by": "closes_on",
    }.get(key, key)  # fmt: skip
    found = checked({key: value}, ["Engineer", *text.split("\n")])
    assert all(v is None for name, v in found.items() if name != column)
    return found[column]


@pytest.mark.parametrize(
    ("degree", "text", "kept"),
    [
        ("bachelors", "BE/B.Tech in Computer Science", True),
        ("bachelors", "Any graduate can apply", True),
        ("bachelors", "It will be in Pune", False),  # "be" is no B.E.
        ("masters", "MBA in Finance", True),
        ("masters", "Bachelor's degree in Finance", False),
        ("diploma", "Diploma / ITI in Fitter trade", True),
        ("diploma", "Within its limits", False),
        ("school", "12th pass", True),
        ("school", "B.Tech in any stream", False),
        ("phd", "Ph.D. in Physics", True),
        ("doctor", "Ph.D. in Physics", False),
    ],
)
def test_degree(degree: str, text: str, kept: bool) -> None:
    assert fact("degree", degree, text) == (degree if kept else None)


def test_a_branch_must_stand_by_the_education_asked_for() -> None:
    text = "Repair electrical panels\nKeep a log\nRead drawings\nB.E. in Mechanical Engineering"
    said = ["Electrical", "Mechanical", "Civil", "Astrology", 7]
    assert fact("branches", said, text) == ("Mechanical",)
    assert fact("branches", ["Electrical"], "Education\nElectrical or similar") == ("Electrical",)
    assert fact("branches", "Mechanical", text) is None


def test_benefits_are_known_names_with_words_for_them() -> None:
    text = "Medical insurance for you and your family, 26 days of annual leave, PF"
    said = ["Retirement savings", "Health insurance", "Paid leave", "Company stock", "Free cars"]
    assert fact("benefits", said, text) == ("Health insurance", "Retirement savings", "Paid leave")


@pytest.mark.parametrize(
    ("shift", "text", "kept"),
    [
        ("night", "Shift: 9:30 PM - 6:30 AM IST", True),
        ("night", "US shift", True),
        ("evening", "Hyderabad and Hybrid (11:30 AM IST to 8:30 PM IST)", False),  # by day
        ("day", "Hyderabad and Hybrid (11:30 AM IST to 8:30 PM IST)", True),
        ("evening", "Join us from 9 AM to 6 PM", False),
        ("evening", "Hours: 1 PM to 10 PM", True),
        ("evening", "Hours: 3 PM to 12 AM", True),
        ("day", "Hours: 6 PM to 3 AM", False),
        ("evening", "Evening shift. Interviews from 10 AM to 1 PM", True),
        ("night", "A growing market", False),
        ("rotating", "24x7 rotational shifts", True),
        ("rotating", "Night shift", False),
        ("day", "General shift", True),
        ("day", "Join us today", False),
    ],
)
def test_shift(shift: str, text: str, kept: bool) -> None:
    assert fact("shift", shift, text) == (shift if kept else None)


@pytest.mark.parametrize(
    ("key", "value", "text", "kept"),
    [
        ("travel", True, "Willingness to travel up to 30%", True),
        ("travel", True, "Travel: 10% of the time", True),
        ("travel", True, "Travel Required: No", None),
        ("travel", True, "Work with our clients", None),
        ("travel", False, "Travel Required: None", False),
        ("travel", False, "Travel: 0%", False),
        ("travel", False, "Travel required: 0% - 25%", None),
        ("travel", False, "Willing to travel", None),
        ("travel", "true", "Willing to travel", None),
        ("relocation", True, "Relocation Assistance Provided: Yes", True),
        ("relocation", True, "No relocation assistance offered", None),
        ("relocation", False, "Relocation Provided: None", False),
        ("relocation", False, "Relocation assistance is not available", False),
        ("relocation", False, "Relocation support for you", None),
        ("walk_in_interview", True, "Walk-in interview on Saturday", True),
        ("walk_in_interview", True, "Requires standing and walking", None),
        ("walk_in_interview", True, "Mode of interview: walk in", True),
        ("walk_in_interview", True, "Direct Walk-In: 10 am", True),
        ("walk_in_interview", True, "Service walk-in customers", None),
        ("walk_in_interview", True, "Conduct hiring drives, walk-in interviews and camps", None),
        ("walk_in_interview", False, "Walk-in interview on Saturday", None),
        ("for_women", True, "Female candidates preferred", True),
        ("for_women", True, "We welcome everyone", None),
    ],
)
def test_yes_or_no(key: str, value: object, text: str, kept: bool | None) -> None:
    assert fact(key, value, text) is kept


@pytest.mark.parametrize(
    ("value", "text", "kept"),
    [
        (7, "Minimum CGPA of 7.0 out of 10", 7),
        (6.5, "CGPA: 6.5 & above", 6.5),
        (3.5, "A GPA of 3.5 or above", None),  # on a scale of four
        (7, "Mediclaim and GPA\nPaid leave\n7 days", None),  # an insurance
        (8, "CGPA of 7.0", None),
    ],
)
def test_cgpa(value: float, text: str, kept: float | None) -> None:
    assert fact("cgpa", value, text) == kept


def test_marks_are_a_percentage_in_the_text() -> None:
    assert fact("marks", 60, "Minimum 60% marks throughout") == 60
    assert fact("marks", 60, "At least 60 people") is None
    assert fact("marks", 10, "Travel 10%") is None


@pytest.mark.parametrize(
    ("years", "text", "kept"),
    [
        ([2026, 2025], "2025/26 batch", (2025, 2026)),
        ([2023, 2024, 2025, 2026], "Batch 2023-2026", (2023, 2024, 2025, 2026)),
        ([2026, 2027], "2026 batch", None),  # half of it is made up
        ([2026.0], "2026 batch", None),
        ([True], "2026 batch", None),
    ],
)
def test_grad_years(years: object, text: str, kept: tuple[int, ...] | None) -> None:
    assert fact("batch", years, text) == kept


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("Posting End Date: 2027-01-07", True),
        ("Closing date: 7th January 2027", True),
        ("Last date to apply: January 7, 2027", True),
        ("Apply by 7-Jan-2027", True),
        ("Apply by 07/01/2027", False),  # or the first of July
        ("Apply by 31/12/2026", False),
        ("Apply by 7 January", False),
        ("Apply soon", False),
    ],
)
def test_a_closing_date_has_one_reading(text: str, kept: bool) -> None:
    assert fact("apply_by", "2027-01-07", text) == ("2027-01-07" if kept else None)


def test_a_numeric_date_counts_when_only_one_order_is_a_date() -> None:
    assert fact("apply_by", "2026-12-31", "Apply by 31/12/2026") == "2026-12-31"
    assert fact("apply_by", "2027-01-31", "Apply by 01/31/2027") == "2027-01-31"
    assert fact("apply_by", "2027-02-30", "Apply by 30/02/2027") is None
    assert fact("apply_by", "soon", "Apply by 31/12/2026") is None


def test_an_industry_needs_a_known_name_and_words_of_the_posting() -> None:
    text = "We run 40 hospitals\nacross India"
    said = {"quote": "run 40 hospitals across", "name": "Healthcare"}
    assert fact("industry", said, text) == "Healthcare"
    assert fact("industry", {**said, "name": "Hospitals"}, text) is None
    assert fact("industry", {**said, "quote": "run 4 hospitals"}, text) is None
    assert fact("industry", {**said, "quote": "hospitals"}, text) is None  # too little
    assert fact("industry", {**said, "quote": None}, text) is None
    assert fact("industry", "Healthcare", text) is None
    named = {"industry": {"quote": "City Hospitals Ltd", "name": "Healthcare"}}
    assert checked(named, ["Join City Hospitals Ltd"], "City Hospitals")["industry"] is None


def test_a_name_near_enough_to_a_known_one_is_taken_for_it() -> None:
    text = "B.E. in Electronics or Electrical Engineering"
    assert fact("branches", ["Electronics"], text) == ("Electronics & Communication",)
    assert fact("branches", ["Astrology"], text) is None


def test_a_legal_notice_offers_no_leave() -> None:
    notice = "No discrimination for a medical condition (including family and medical leave)"
    assert fact("benefits", ["Paid leave"], notice) is None


def test_travel_is_said_in_words() -> None:
    assert fact("travel", "yes", "Travel needed: 10%") is True
    assert fact("travel", "no", "No travel") is False
    assert fact("travel", "none", "Travel needed: 10%") is None


@pytest.mark.parametrize(
    "text",
    [
        "5 working days per week and 2 rotational weekly offs",
        "Take part in rotational weekend and holiday support",
        "Provide 24x7 incident response",
        "Participate in 24x7 on-call / shift support, where required",
        "A rotating on-call schedule",
    ],
)
def test_what_rotates_besides_a_shift_does_not_count(text: str) -> None:
    assert fact("shift", "rotating", text) is None
    assert fact("shift", "rotating", f"{text}. Shift: Rotational shift 24*7") == "rotating"


def test_on_call_duty_is_no_rotating_shift() -> None:
    assert fact("shift", "rotating", "On-call support on a defined rotation") is None
    assert fact("shift", "rotating", "Shifts are on rotation") == "rotating"
