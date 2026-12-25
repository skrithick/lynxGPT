"""A key point says less than a line of the posting, never anything else."""

from __future__ import annotations

import pytest

from jobs.points import Line, key_points

LINES = [
    Line("Payables Analyst"),
    Line("8\u201310 years of relevant Accounts Payable experience, with hands-on expertise"),
    Line("2 years of team leadership in a shared service"),
    Line("Proficiency in MS Excel, including pivot tables and lookup functions"),
    Line("Working experience in Oil and Gas or Marine companies will be preferred"),
    Line("Programs written in Java or Python for the reports"),
    Line("Direct team management is not mandatory for this position"),
    Line("Maintain accurate records of customer interactions in our Customer Connect system."),
    Line("SAP certification", preferred=True),
    Line("Models built with SQL and reviewed in pull requests"),
    Line("Train the processors on requirements, exceptions and system functionality"),
    Line("Bachelor's degree in Commerce, Accounting, or related field of study"),
]


@pytest.mark.parametrize(
    "point",
    [
        "8-10 years of Accounts Payable experience",
        "MS Excel with pivot tables",
        "Oil and Gas or Marine experience (preferred)",
        "Reports in Java or Python",
        "Maintain customer records in Customer Connect",
        "SAP certification (preferred)",
        "SQL",
        "Train the processors on requirements",  # "exceptions" limits nothing
        "Bachelor's degree in Commerce or related field",
    ],
)
def test_a_shorter_true_point_is_kept(point: str) -> None:
    assert key_points([f" {point}. "], LINES, 7) == (point,)


@pytest.mark.parametrize(
    "point",
    [
        "8-10 years of team leadership",  # the years of another line
        "12 years of Accounts Payable experience",
        "MS Excel and Tableau with pivot tables",
        "Oil and Gas or Marine experience",  # only preferred
        "Reports in Java and Python",
        "Direct team management",  # not needed
        "Bachelor's degree in Commerce",  # or a related field
        "Close new sales deals every quarter",
        "# Accounts Payable experience",
        "Accounts Payable experience, see https://a.in",
        "Accounts Payable experience " * 8,
        "",
        7,
        None,
    ],
)
def test_a_point_that_says_something_else_is_dropped(point: object) -> None:
    assert key_points([point], LINES, 7) == ()


def test_points_are_few_and_not_repeated() -> None:
    given = [
        "MS Excel with pivot tables",
        "MS excel with pivot tables.",
        "Reports in Java or Python",
    ]
    assert key_points(given, LINES, 7) == (given[0], given[2])
    assert key_points(given, LINES, 1) == (given[0],)
    assert key_points("MS Excel", LINES, 7) == ()
    assert key_points(given, [], 7) == ()


def test_a_point_from_the_preferred_section_is_marked_so() -> None:
    assert key_points(["SAP certification"], LINES, 7) == ("SAP certification (preferred)",)
