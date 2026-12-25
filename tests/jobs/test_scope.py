from __future__ import annotations

import pytest

from jobs.scope import (
    is_fresher_role,
    labelled_years,
    required_years,
    what_it_asks,
)


@pytest.mark.parametrize(
    "title",
    [
        "Software Engineering Intern",
        "Software Engineering PhD Intern, Summer 2027",
        "Interim Engineering Intern_2027_HW",
        "Summer Internship - Data",
        "Graduate Engineer Trainee",
        "Management Trainee",
        "Manager Trainee",
        "Apprentice Technical Engineer",
        "Apprenticeship - Finance",
        "Fresher - Java Developer",
        "New College Grad 2026 - ASIC",
        "New Graduate Software Engineer",
        "Recent Graduate Analyst",
        "Entry Level Associate",
        "Entry-Level Support Engineer",
        "Early Career Software Engineer",
        "Junior Developer",
        "Jr. Data Analyst",
        "Summer Analyst",
        "2027 Campus Hire_Engineer_SW",
        "Co-op Student",
        "University Hire - Software",
        "Graduate Analyst",
        "Product Manager Intern",
    ],
)
def test_fresher_titles_are_kept_whatever_else_they_say(title: str) -> None:
    assert is_fresher_role(title, description="Requires 10+ years of experience.")


@pytest.mark.parametrize(
    "title",
    [
        "Senior Software Engineer",
        "Sr. Data Analyst",
        "Lead Engineer, Senior - Android Product Integration",
        "TECHNICAL LEAD L1",
        "Principal Manager, Tech (GAITech)",
        "Staff Business Systems Analyst",
        "Product Manager",
        "Director of Engineering",
        "Head of Sales",
        "Vice President, Travel & Expense Management",
        "Solution Architect",
        "Software Engineer III",
        "Campus Recruiter",
        "Internship Program Manager",
        "University Relations Lead",
        "Graduate Program Director",
        "Internal Audit Manager",
        "GM - Saidham Large",
        "HOD - FnB Content",
        "SDE-3, FPG Engineering",
        "Financial Analyst 4",
        "Shift incharge",
    ],
)
def test_senior_titles_are_dropped(title: str) -> None:
    assert not is_fresher_role(title)


@pytest.mark.parametrize(
    "title",
    [
        "Lead Generation Executive",
        "Internal Communications Associate",
        "International Sales Rep",
        "Staff Nurse",
    ],
)
def test_words_that_only_look_senior_or_fresher_decide_nothing(title: str) -> None:
    # no years and nothing senior: it stays, because finding every fresher role comes first
    assert is_fresher_role(title, description="Join our team.")
    assert not is_fresher_role(title, description="Requires 6+ years of experience in sales.")


@pytest.mark.parametrize(
    ("description", "keep"),
    [
        ("Experience: 0-2 years", True),
        ("Experience: 0-2 Years", True),
        ("Experience: 1-3 Years", True),
        ("Years of Experience:0 to 1 years", True),
        ("Minimum 1 year(s) of experience is required", True),
        ("2+ years of relevant experience", True),
        ("2 years of experience in sales, advertising", True),
        ("at least two years of work experience", True),
        ("1–2 years of experience in a graphic design role", True),
        ("Experience: 2-3 years", True),
        ("Experience: 2-5 years", True),  # it starts at the edge of what was asked for
        ("Experience: 3-5 Years", False),
        ("Minimum 3 year(s) of experience is required", False),
        ("Minimum 7.5 year(s) of experience is required", False),
        ("Qualifications: 6-8 Years of relevant experience in Fund Accounting", False),
        ("8+ years of progressive experience in Human Resources", False),
        ("three years of industry experience", False),
        # alternatives: the base requirement counts
        (
            "Bachelor's and 2+ years of work experience, or Master's and 1+ year of work",
            True,
        ),
        (
            "Bachelor's and 4+ years of work experience, or Master's and 3+ years of work",
            False,
        ),
        # stacked skills: the highest counts
        ("5+ years of experience with Java and 2+ years of experience with Python", False),
        # what isn't about the job's requirement
        ("Educational Qualification: 15 years full time education", True),
        ("Must have 16 years of education and a degree", True),
        ("A 4 year degree. No work needed.", True),
        ("Accenture has over 25 years of experience in consulting.", True),
        ("Minimum 2 years of experience. Preferred: 7+ years of experience.", True),
        (
            "Minimum Qualifications: 1+ year of experience. "
            "Preferred Qualifications: 5+ years of experience leading teams.",
            True,
        ),
        # a figure counts unless it's clearly about something else
        ("5+ years in device modeling", False),
        ("You bring 4 years in sales.", False),
        ("We have grown for over 15 years in India.", True),
        ("Trained 500 people in the last 3 years.", True),
        ("This is a 3 year contract.", True),
        ("Founded 12 years ago.", True),
        # a higher figure for a lesser qualification isn't what a graduate needs
        ("A bachelor's and 1+ year of work, OR a high school diploma and 4+ years of work.", True),
        ("BE with 3+ years of work or a diploma with 5+ years of work", False),
        ("A high school diploma and 4+ years of work.", False),
        # vague wording doesn't rule a job out
        ("Requires proven videography experience.", True),
        ("Requires significant experience in AI engineering.", True),
        ("A bachelor's and 1+ year of technical support, OR 3+ years of technical support.", True),
        ("3+ years of technical support, OR a bachelor's and 1+ year of technical support.", True),
        # Microsoft's wording, where "or related field" comes before the first figure
        (
            "Bachelor's in Computer Science, or related field AND 1+ years of support OR 3+ years "
            "of support OR equivalent experience",
            True,
        ),
        # Qualcomm's wording: a PhD route doesn't make it a fresher job
        (
            "Bachelor's in CS, or related field and 4+ years of work. OR Master's in CS, or "
            "related field and 3+ years of work. OR PhD in CS, or related field and 2+ years.",
            False,
        ),
        (
            "Bachelor's in CS, or related field and 2+ years of work. OR Master's in CS, or "
            "related field and 1+ year of work. OR PhD in CS, or related field.",
            True,
        ),
        ("A master's and 1+ year of work, or a bachelor's and 3+ years of work.", True),
        ("A PhD and 1+ year of work.", True),
        # the next sentence's "nice to have" isn't about this figure
        ("6-10 yrs of relevant Work Exp. Nice to have Familiarity with SQL.", False),
        # an only figure counts even if it's "preferred"
        ("Preferred Qualifications: Exp 7+ years Experience in semiconductors", False),
        ("Some experience with Python helps.", True),
        ("This role is open to freshers.", True),
        ("Recent graduates are welcome.", True),
        ("You are currently enrolled in a degree programme.", True),
        ("Great role in our team.", True),
        ("Seeking a seasoned engineer.", True),
        ("Requires extensive experience in sales.", True),
    ],
)
def test_a_neutral_title_is_decided_by_the_experience_asked_for(
    description: str, keep: bool
) -> None:
    assert is_fresher_role("Software Engineer", description=description) is keep


@pytest.mark.parametrize(
    ("level", "keep"),
    [
        ("Experience: 0-2 years", True),
        ("0-1 years", True),
        ("Entry Level Talent", True),
        ("Entry", True),
        ("University Intern", True),
        ("Recent College Grads", True),
        ("New College Graduate", True),
        ("Early career or internship", True),
        ("Experience: 5-10 years", False),
        ("18-20 years", False),
        ("8+ years", False),
    ],
)
def test_the_sites_own_level_beats_the_text(level: str, keep: bool) -> None:
    opposite = "Requires 9+ years of experience." if keep else "No prior experience needed."
    assert is_fresher_role("Analyst", description=opposite, experience_level=level) is keep


def test_a_senior_title_with_a_fresher_level_is_the_sites_call() -> None:
    assert is_fresher_role("Account Manager, Engage", experience_level="Early career or internship")


def test_an_internship_job_type_counts() -> None:
    assert is_fresher_role("Data Analyst", job_type="Internship")


def test_a_title_with_no_text_stays_because_nothing_says_it_needs_experience() -> None:
    assert is_fresher_role("Software Engineer")


@pytest.mark.parametrize(
    ("text", "years"),
    [
        ("0 to 2+ years of experience", (0, 2)),
        ("3 to 5+ years of experience", (3, 5)),
        ("5+ years experience", (5, None)),
        ("Experience: 10-12 years", (10, 12)),
        ("nothing here", None),
        (None, None),
        ("<li>4+ years of <b>work</b> experience</li>", (4, None)),
    ],
)
def test_required_years(text: str | None, years: tuple[float, float | None] | None) -> None:
    assert required_years(text) == years


@pytest.mark.parametrize(
    "title",
    [
        "Sr. Associate - Quality Analyst",
        "Community Management Associate, Selling Partner Support",
        "ACES Manager, External Fulfillment",
        "SDE-II, Mobile",
        "Campus Recruiter",
    ],
)
def test_a_senior_sounding_title_stays_if_its_text_asks_little(title: str) -> None:
    assert is_fresher_role(title, description="Requires 1+ year of experience.")


def test_a_senior_title_goes_if_its_text_asks_more_or_says_nothing() -> None:
    assert not is_fresher_role("Senior Associate", description="Requires 4+ years of experience.")
    assert not is_fresher_role("Senior Associate", description="Join our team.")
    assert not is_fresher_role("Senior Associate")


def test_a_title_that_is_never_a_fresher_role_goes_whatever_its_text_says() -> None:
    assert not is_fresher_role("Director of Engineering", description="Requires 1+ year of work.")


def test_the_sites_word_for_experienced_only_counts_if_the_text_is_silent() -> None:
    assert is_fresher_role("Analyst", "No prior experience needed.", experience_level="Experienced")
    assert not is_fresher_role("Analyst", "Join our team.", experience_level="Mid/Senior")
    assert is_fresher_role("Systems Engineer", experience_level="2-3 years")
    assert not is_fresher_role("Systems Engineer", experience_level="3-5 years")


def test_a_decision_can_be_checked_against_the_words_it_rests_on() -> None:
    text = "Great team. You need 4+ years of experience in sales. Apply now."
    assert what_it_asks(text) == "Great team. You need 4+ years of experience in sales. Apply now."
    assert what_it_asks("Join our team.") is None


@pytest.mark.parametrize("title", ["Platform Software Engineer 2", "Analyst II", "SDE-II"])
def test_a_second_level_title_stays_when_its_text_says_nothing(title: str) -> None:
    assert is_fresher_role(title, description="Join our team.")
    assert not is_fresher_role(title, description="Requires 5+ years of experience.")


@pytest.mark.parametrize(
    ("text", "years"),
    [
        ("- Experience: 4-5 Years Location: Mumbai\nTesting (3+ years)", (4, 5)),
        ("Experience: 5–8 years\n- Minimum 5 years in sales", (5, 8)),
        ("Total experience required - 0 to 2 yrs.", (0, 2)),
        ("Experience: 12–16 Years\nMinimum 7.5 year(s) of experience is required", None),
        ("Experience: 8 - 14 years\n- Relevant 8-12 years of experience in tax", None),
        ("Experience: 3-5 years in Java", None),  # of a skill, perhaps
        ("Experience: 5+ years", None),
    ],
)
def test_a_labelled_range_counts_unless_the_text_contradicts_it(
    text: str, years: tuple[float, float] | None
) -> None:
    assert labelled_years(text) == years
