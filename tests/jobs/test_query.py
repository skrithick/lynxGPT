"""What a search finds and in which order, over a small hand-written index."""

from __future__ import annotations

import itertools
from collections.abc import Iterator
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from index_example import NOW, build, find, job

from jobs.query import INDIA, WORDS, get_job, stats
from jobs.query import JOBS as LOCAL
from lynxlib.core.clock import SystemClock
from lynxlib.core.errors import NotFound, ServiceUnavailable, ValidationFailed
from lynxlib.search.local import FACET_SIZE, LocalIndex, LocalPage, suggest

JOBS = [
    job(
        "java-blr",
        "Java Developer",
        "Infosys",
        "Bangalore, Karnataka",
        skills=["Java", "Spring Boot"],
        exp=(2, 5),
    ),
    job("java-pune", "Java Developer", "Wipro", "Pune", skills=["Java"], exp=(5, 8), days=3),
    job(
        "java-old",
        "Senior Java Developer - Payments Platform Engineering",
        "Barclays",
        "Pune",
        skills=["Java"],
        days=90,
        exp=(8, 12),
    ),
    job("java-thin", "Java Developer", "Nameless", "Pune", quality="thin", days=3),
    job(
        "js-1",
        "JavaScript Developer",
        "Zoho",
        "Chennai",
        skills=["JavaScript", "React"],
        exp=(1, 3),
    ),
    job(
        "react",
        "React.js Developer",
        "Swiggy",
        "Bengaluru",
        skills=["React", "JavaScript"],
        work_mode="hybrid",
        exp=(2, 4),
    ),
    job(
        "node",
        "Backend Engineer (Node JS)",
        "Razorpay",
        "Bengaluru",
        skills=["Node.js", "AWS"],
        exp=(3, 6),
    ),
    job("sde2", "SDE II", "Amazon", "Hyderabad, Telangana", skills=["Java", "AWS"], exp=(3, None)),
    job("swe", "Software Engineer", "Google", "Hyderabad", skills=["C++", "Python"], exp=(1, None)),
    job("swe-dev", "Software Developer", "TCS", "Mumbai", skills=["C#", ".NET"], exp=(0, 2)),
    job(
        "dotnet",
        ".NET Developer",
        "Capgemini",
        "Mumbai",
        skills=[".NET", "C#", "SQL Server"],
        exp=(4, 7),
    ),
    job("cpp", "C++ Developer", "Nvidia", "Pune", skills=["C++", "Linux"], exp=(3, 6)),
    job("csharp", "C# Developer", "Siemens", "Gurgaon", skills=["C#"], exp=(3, 5)),
    job(
        "c-only",
        "Embedded C Engineer",
        "Bosch",
        "Coimbatore",
        skills=["Embedded C"],
        category="Electrical & Electronics",
    ),
    job(
        "py-fresher", "Python Developer Trainee", "Mindtree", "Pune", skills=["Python"], exp=(0, 1)
    ),
    job(
        "py-senior",
        "Python Developer",
        "Persistent",
        "Pune",
        skills=["Python", "Django"],
        exp=(6, 9),
    ),
    job(
        "ml",
        "Machine Learning Engineer",
        "Flipkart",
        "Bengaluru",
        skills=["Python", "TensorFlow"],
        category="Data & AI",
        exp=(3, 6),
    ),
    job(
        "ml-abbr",
        "ML Engineer",
        "Ola",
        "Bengaluru",
        skills=["PyTorch"],
        category="Data & AI",
        exp=(2, 4),
    ),
    job(
        "da-remote",
        "Data Analyst",
        "Deloitte",
        "Remote - India",
        remote=True,
        skills=["SQL", "Power BI"],
        category="Data & AI",
        exp=(1, 3),
    ),
    job(
        "da-office",
        "Data Analyst",
        "KPMG",
        "Delhi",
        work_mode="onsite",
        skills=["SQL", "Excel"],
        category="Data & AI",
        days=1,
    ),
    job(
        "de", "Data Engineer", "PhonePe", "Bengaluru", skills=["Spark", "SQL"], category="Data & AI"
    ),
    job("ba", "Business Analyst", "Accenture", "Bengaluru", category="Consulting", skills=["SQL"]),
    job("hr", "HR Executive", "Titan", "Bengaluru", category="HR", skills=["Payroll"]),
    job("hr-long", "Human Resources Manager", "Britannia", "Kolkata", category="HR"),
    job("qa", "QA Engineer", "Freshworks", "Chennai", skills=["Selenium"], exp=(2, 4)),
    job("qa-long", "Quality Assurance Analyst", "Cognizant", "Chennai", skills=["Manual Testing"]),
    job(
        "devops", "DevOps Engineer", "Hotstar", "Mumbai", skills=["Kubernetes", "Terraform", "AWS"]
    ),
    job("fullstack", "Full Stack Developer", "Zomato", "Gurugram", skills=["React", "Node.js"]),
    job("gis", "Remote Sensing Scientist", "ISRO", "Bengaluru", category="Other"),
    job("bank", "Relationship Manager", "Bank of Baroda", "Mumbai", category="Banking & Insurance"),
    job("bank-2", "Branch Manager", "HDFC", "Vadodara", category="Banking & Insurance"),
    job(
        "sales-1",
        "Sales Manager",
        "Bigbrand",
        "Mumbai",
        category="Sales",
        days=1,
        said_pay=(1200000, 1800000, "INR", "year"),
    ),
    job(
        "sales-2",
        "Sales Manager",
        "Bigbrand",
        "Delhi",
        category="Sales",
        days=1,
        said_pay=(50000, 60000, "INR", "month"),
    ),
    job("sales-3", "Sales Manager", "Bigbrand", "Pune", category="Sales", days=1),
    job(
        "sales-4",
        "Sales Manager",
        "Bigbrand",
        "Chennai",
        category="Sales",
        days=1,
        said_pay=(90000, 120000, "USD", "year"),
    ),
    job("sales-5", "Sales Manager", "Smallbrand", "Kochi", category="Sales", days=4),
    job("nurse", "Staff Nurse", "Apollo", "Chennai", category="Healthcare", work_mode="onsite"),
    job("tcs", "Project Lead", "Tata Consultancy Services", "Noida", exp=(8, 12)),
    job(
        "raw",
        "Kotlin Developer",
        "Startup",
        "Jaipur",
        raw=True,
        body="## Role\nBuild apps for our customers in the travel business, with a small team.\n"
        "- 3-5 years of experience in Kotlin and Docker",
    ),
    job(
        "intern", "Marketing Intern", "Nykaa", "Mumbai", category="Marketing", job_type="Full time"
    ),
    job(
        "contract",
        "Site Engineer",
        "L&T",
        "Surat",
        category="Civil & Construction",
        job_type="Fixed Term Contract",
    ),
]


@pytest.fixture(scope="module")
def index(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LocalIndex]:
    reader = build(tmp_path_factory.mktemp("index") / "index.sqlite", JOBS)
    yield reader
    reader.close()


def ids(page: LocalPage) -> list[str]:
    return [item["id"] for item in page.items]


@pytest.mark.parametrize(
    ("q", "first"),
    [
        # the exact title before a longer one, new before old, good before thin
        ("java developer", ["java-pune", "java-blr"]),
        ("java developer bangalore", ["java-blr"]),
        ("Java jobs in Bengaluru", ["java-blr"]),
        ("java", ["java-pune", "java-blr"]),
        ("sde", ["sde2"]),
        ("software engineer", ["swe"]),
        ("ml engineer", ["ml-abbr", "ml"]),
        ("machine learning", ["ml", "ml-abbr"]),
        ("hr", ["hr", "hr-long"]),
        ("qa", ["qa", "qa-long"]),
        ("ba", ["ba"]),
        ("reactjs", ["react"]),
        ("react.js developer", ["react"]),
        ("js developer", ["js-1"]),
        ("c++", ["cpp"]),
        ("c#", ["csharp"]),
        (".net developer", ["dotnet"]),
        ("node js", ["node"]),
        ("full-stack", ["fullstack"]),
        ("k8s", ["devops"]),
        ("remote data analyst", ["da-remote"]),
        ("data analyst work from home", ["da-remote"]),
        ("remote sensing", ["gis"]),
        ("fresher python pune", ["py-fresher"]),
        ("7 years experience python", ["py-senior"]),
        ("bank of baroda", ["bank"]),
        ("tcs", ["tcs", "swe-dev"]),
        ("infosys java", ["java-blr"]),
        ("devloper kotlin", ["raw"]),
        ("nurse", ["nurse"]),
        ("marketing intern", ["intern"]),
        ("java dev", ["java-pune", "java-blr"]),
        ("machi", ["ml"]),
    ],
)
def test_the_best_jobs_come_first(index: LocalIndex, q: str, first: list[str]) -> None:
    assert ids(find(index, q))[: len(first)] == first


@pytest.mark.parametrize(
    ("q", "absent"),
    [
        ("java", {"js-1", "react"}),
        ("c++", {"csharp", "c-only"}),
        ("c#", {"cpp", "c-only"}),
        ("remote data analyst", {"da-office"}),
        ("fresher python pune", {"py-senior"}),
        ("bank of baroda", {"bank-2"}),
    ],
)
def test_what_does_not_match_is_left_out(index: LocalIndex, q: str, absent: set[str]) -> None:
    assert not absent & set(ids(find(index, q)))


@pytest.mark.parametrize(
    ("q", "corrected", "first"),
    [
        ("devloper java", "developer java", "java-pune"),
        ("pyhton developer", "python developer", "py-fresher"),
        ("machien learning", "machine learning", "ml-abbr"),
        ("kuberntes", "kubernetes", "devops"),
        ("staff nurse banglore", None, "nurse"),
        ("java developer", None, "java-pune"),
        ("devel", None, None),
    ],
)
def test_typos(index: LocalIndex, q: str, corrected: str | None, first: str | None) -> None:
    page = find(index, q)
    assert page.corrected == corrected
    if first:
        assert first in ids(page)[:2]


def test_too_few_hits_bring_jobs_without_a_word(index: LocalIndex) -> None:
    found = ids(find(index, "java developer kubernetes"))
    assert "devops" in found
    assert "java-pune" in found
    # Everything asked for comes before what lacks some of it.
    assert ids(find(index, "data engineer spark"))[0] == "de"


def test_an_unknown_word_does_not_empty_the_page(index: LocalIndex) -> None:
    assert ids(find(index, "java developer qqqqzz"))[0] == "java-pune"
    assert find(index, "qqqqzz").total == 0


def test_a_city_gives_way_before_other_wishes(index: LocalIndex) -> None:
    assert ids(find(index, "staff nurse pune"))[0] == "nurse"
    assert find(index, "remote data analyst").total == 1
    assert ids(find(index, "remote staff nurse")) == ["nurse"]  # better than an empty page


@pytest.mark.parametrize(
    "q",
    ['"', "'; DROP TABLE docs; --", "a AND", "NEAR(", "title:java", "*", "java*", "-", "()", "%",
     "\\", "\x00", "💼", "नौकरी", "c++ OR", '"java" NOT "x"', "^java", "a" * 200, "{x}:y", "é"],
)  # fmt: skip
def test_no_query_breaks_the_search(index: LocalIndex, q: str) -> None:
    find(index, q)
    suggest(index, q)
    assert find(index).total == len(JOBS)


def test_filters(index: LocalIndex) -> None:
    assert set(ids(find(index, city=["Chennai"]))) == {"js-1", "qa", "qa-long", "sales-4", "nurse"}
    assert ids(find(index, city=["calcutta"])) == ["hr-long"]
    assert find(index, city=["Chennai", "Kolkata"]).total == 6
    assert ids(find(index, category=["healthcare"])) == ["nurse"]
    assert ids(find(index, company=["bigb"], city=["Delhi"])) == ["sales-2"]
    assert ids(find(index, skills_all=["react,Node.js"])) == ["fullstack"]
    assert set(ids(find(index, skills_all=["React"]))) == {"react", "js-1", "fullstack"}
    assert ids(find(index, job_type=["internship"])) == ["intern"]
    assert ids(find(index, job_type=["Contract"])) == ["contract"]
    assert ids(find(index, work_mode=["hybrid"])) == ["react"]
    assert ids(find(index, remote=True)) == ["da-remote"]
    assert find(index, remote=False).total == len(JOBS) - 1
    assert ids(find(index, location="telang")) == ["sde2"]
    assert "java-blr" in ids(find(index, location="Bengaluru"))
    assert ids(find(index, experience_level="3-5")) == []  # no words, so nothing it could match
    assert ids(find(index, site="titan")) == ["hr"]
    assert find(index, country="US").total == 0
    assert find(index, country="in").total == len(JOBS)
    assert "da-office" in ids(find(index, posted_days=2))
    assert "java-blr" not in ids(find(index, posted_days=2))
    after = (NOW - timedelta(days=5)).date()
    assert {"java-pune", "sales-5"} <= set(ids(find(index, posted_after=after)))


def test_salaries_are_compared_in_rupees_a_year(index: LocalIndex) -> None:
    assert ids(find(index, min_salary=700_000)) == ["sales-1", "sales-2"]
    assert ids(find(index, min_salary=720_001)) == ["sales-1"]  # 60,000 a month
    by_pay = ids(find(index, sort="salary"))
    assert by_pay[:2] == ["sales-1", "sales-2"]
    assert len(by_pay) == len(JOBS)


def test_experience_fits_the_seeker(index: LocalIndex) -> None:
    found = set(ids(find(index, exp=7)))
    assert {"py-senior", "java-pune", "sde2"} <= found
    assert not {"java-blr", "py-fresher", "tcs", "nurse"} & found  # too junior, too senior, unknown
    assert {"swe-dev", "py-fresher", "hr"} <= set(ids(find(index, exp=0)))


def test_a_job_that_asks_for_more_than_a_year_is_not_for_freshers(index: LocalIndex) -> None:
    found = {i["id"]: i for i in find(index, fresher=True).items}
    assert {"py-fresher", "swe-dev", "swe", "intern", "hr"} <= set(found)
    assert not {"java-blr", "react", "ml-abbr"} & set(found)  # experience_min 2
    assert all((i["experience_min"] or 0) <= 1 for i in found.values())


def test_words_in_the_query_give_way_to_the_filter(index: LocalIndex) -> None:
    assert ids(find(index, "data analyst pune", city=["Delhi"])) == ["da-office"]


def test_newest_first(index: LocalIndex) -> None:
    dates = [i["posted_at"] for i in find(index, sort="newest").items]
    assert dates == sorted(dates, reverse=True)


def test_one_employer_does_not_fill_the_top(index: LocalIndex) -> None:
    found = ids(find(index, "sales manager"))
    assert "sales-5" in found[:3]
    assert set(found) == {f"sales-{n}" for n in range(1, 6)}


@pytest.mark.parametrize("sort", ["relevance", "newest", "salary"])
def test_pages_join_up(index: LocalIndex, sort: Any) -> None:
    for q in ("", "developer"):
        whole = ids(find(index, q, sort=sort))
        parts = [ids(find(index, q, sort=sort, limit=7, offset=n)) for n in range(0, 49, 7)]
        assert list(itertools.chain(*parts)) == whole
        assert len(set(whole)) == len(whole) == find(index, q).total


def test_facets_ignore_their_own_filter(index: LocalIndex) -> None:
    page = find(index, city=["Chennai"], category=["Software"])
    assert page.facets is not None
    assert dict(page.facets["city"])["Pune"] == 6
    assert dict(page.facets["category"]) == {"Software": 3, "Sales": 1, "Healthcare": 1}
    assert dict(page.facets["company"]) == {"Zoho": 1, "Freshworks": 1, "Cognizant": 1}
    everything = find(index).facets
    assert everything is not None
    assert all(len(v) <= FACET_SIZE for v in everything.values())
    assert everything["company"][0] == ("Bigbrand", 4)
    assert find(index, offset=5).facets is None


def test_facet_counts_match_the_filter(index: LocalIndex) -> None:
    page = find(index, "developer")
    assert page.facets is not None
    for name in ("city", "category", "company", "job_type", "work_mode"):
        for value, count in page.facets[name]:
            assert find(index, "developer", **{name: [value]}).total == count


def test_an_item_has_the_whole_contract(index: LocalIndex) -> None:
    (item,) = find(index, company=["Infosys"]).items
    assert list(item) == [
        "id", "title", "company", "location", "job_type", "salary_text", "salary_min",
        "salary_max", "salary_currency", "salary_period", "posted_at", "remote", "country", "url",
        "first_seen_at", "is_active", "site", "cities", "work_mode", "category", "experience_min",
        "experience_max", "skills", "summary", "fresher", "openings", "closes_on", "industry",
    ]  # fmt: skip
    assert item["cities"] == ["Bengaluru"]
    assert item["site"] == "infosys"


def test_job(index: LocalIndex) -> None:
    found = get_job(index, "java-blr")
    assert found["description"].startswith("## About")
    assert [j["id"] for j in found["similar"]][:2] == ["java-pune", "java-thin"]
    assert "java-blr" not in [j["id"] for j in found["similar"]]
    with pytest.raises(NotFound):
        get_job(index, "nope")


def test_a_text_not_formatted_yet_is_still_useful(index: LocalIndex) -> None:
    found = get_job(index, "raw")
    assert found["skills"] == ["Kotlin", "Docker"]
    assert (found["experience_min"], found["experience_max"]) == (3, 5)
    assert found["summary"].startswith("Build apps for our customers")
    assert found["description"].split("\n\n")[0] == "## Role"
    assert ids(find(index, "docker")) == ["raw"]


@pytest.mark.parametrize(
    ("q", "kind", "text"),
    [
        ("jav", "title", "Java Developer"),
        ("jav", "skill", "JavaScript"),
        ("flip", "company", "Flipkart"),
        ("hyd", "city", "Hyderabad"),
        ("ban", "city", "Bengaluru"),
        ("gurg", "city", "Gurugram"),
        ("trivan", None, None),  # no job there
        ("learning eng", "title", "Machine Learning Engineer"),
        ("kuberntes", "skill", "Kubernetes"),
        ("", None, None),
    ],
)
def test_suggest(index: LocalIndex, q: str, kind: str | None, text: str | None) -> None:
    found = suggest(index, q)
    assert len(found) <= 8
    if kind:
        assert {"kind": kind, "text": text} in found
    else:
        assert found == []


def test_stats(index: LocalIndex) -> None:
    found = stats(index)
    assert found["jobs"] == len(JOBS)
    assert found["companies"] == len({j.company for j in JOBS})
    assert found["added_today"] == 0
    assert datetime.fromisoformat(found["synced_at"]) == NOW


def test_an_empty_index(tmp_path: Path) -> None:
    reader = build(tmp_path / "index.sqlite", [])
    page = find(reader, "java developer pune", exp=2)
    assert (page.items, page.total) == ([], 0)
    assert stats(reader)["jobs"] == 0
    assert suggest(reader, "java") == []
    reader.close()
    with pytest.raises(ServiceUnavailable):
        find(LocalIndex(tmp_path / "missing.sqlite", LOCAL, SystemClock()))


@pytest.mark.parametrize(
    "bad",
    [{"job_type": ["job"]}, {"city": ["x"] * 21}, {"exp": 99}, {"sort": "random"},
     {"company": ["x" * 121]}],
)  # fmt: skip
def test_filters_have_limits(index: LocalIndex, bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationFailed):
        find(index, **bad)


def test_tokens() -> None:
    text = "Sr. C++/C# & ASP.NET, Node.JS, front-end; Café R&D company.net"
    assert WORDS.tokens(text) == [
        "sr", "cplusplus", "csharp", "asp", "dotnet", "nodejs", "frontend", "cafe", "rnd",
        "company", "net",
    ]  # fmt: skip


# --- the facts of a text ---------------------------------------------------------------------


@pytest.fixture(scope="module")
def facts(tmp_path_factory: pytest.TempPathFactory) -> LocalIndex:
    today = NOW.astimezone(INDIA).date()
    return build(
        tmp_path_factory.mktemp("facts") / "jobs.sqlite",
        [
            job(
                "a", "Senior Analyst", "Acme", degree="bachelors", branches=["Civil", "Chemical"],
                benefits=["Bonus", "Meals"], shift="night", travel=True, relocation=True,
                cgpa_min=Decimal("7.50"), marks_min=Decimal("60.0"), grad_years=[2026, 2027],
                walk_in=True, women=True, closes_on=today + timedelta(days=3),
                industry="Healthcare", said_pay=(500000, None, "INR", "year"),
            ),
            job("b", "Clerk", "Acme", degree="diploma", benefits=["Bonus"], travel=False,
                closes_on=today - timedelta(days=1), industry="Healthcare"),
            job("c", "Driver", "Acme", industry="Education"),
            job("d", "Cook", "Bistro", industry="Education"),
            job("e", "Waiter", "Bistro", industry="Healthcare", closes_on=today),
            job("f", "Porter", "Cargo", raw=True),
        ],
    )  # fmt: skip


@pytest.mark.parametrize(
    ("sent", "ids"),
    [
        ({"level": "senior"}, "a"),
        ({"degree": ["bachelors", "diploma"]}, "ab"),
        ({"branch": "Chemical"}, "a"),
        ({"grad_year": 2027}, "a"),
        ({"shift": "night"}, "a"),
        ({"benefits": "bonus"}, "ab"),
        ({"benefits": ["Bonus", "Meals"]}, "a"),
        ({"benefits": "Cars"}, ""),
        ({"travel": "true"}, "a"),
        ({"travel": "false"}, "b"),
        ({"relocation": "true"}, "a"),
        ({"walk_in": "true"}, "a"),
        ({"women": "true"}, "a"),
        ({"salary_shown": "true"}, "a"),
        ({"cgpa": "7.5"}, "abcdef"),
        ({"cgpa": "7"}, "bcdef"),
        ({"closing_days": 0}, "e"),
        ({"closing_days": 2}, "e"),
        ({"closing_days": 3}, "ae"),
    ],
)
def test_filters_on_facts(facts: LocalIndex, sent: dict[str, Any], ids: str) -> None:
    assert sorted(i["id"] for i in find(facts, **sent).items) == list(ids)


@pytest.mark.parametrize("sent", [{"cgpa": "11"}, {"cgpa": "nan"}, {"cgpa": "high"},
                                  {"degree": "wizard"}, {"closing_days": -1}])  # fmt: skip
def test_bad_values_of_facts_are_refused(facts: LocalIndex, sent: dict[str, Any]) -> None:
    with pytest.raises(ValidationFailed):
        find(facts, **sent)


def test_an_industry_is_the_employers_and_only_when_its_texts_agree(facts: LocalIndex) -> None:
    # two of Acme's three texts say healthcare; Bistro's two disagree
    assert {i["id"] for i in find(facts, industry="Healthcare").items} == set("abc")
    assert find(facts, industry="Education").total == 0


def test_a_job_shows_its_facts_and_what_is_not_known(facts: LocalIndex) -> None:
    full, bare = get_job(facts, "a"), get_job(facts, "f")
    assert (full["degree"], full["branches"]) == ("bachelors", ["Civil", "Chemical"])
    assert (full["cgpa_min"], full["marks_min"], full["grad_years"]) == (7.5, 60, [2026, 2027])
    assert full["travel"] is True
    assert get_job(facts, "b")["travel"] is False
    assert (bare["travel"], bare["branches"], bare["closes_on"]) == (None, [], None)


def test_facets_of_facts(facts: LocalIndex) -> None:
    counted = find(facts).facets
    assert counted is not None
    assert counted["travel"] == [("false", 1), ("true", 1)]
    assert dict(counted["benefits"]) == {"Bonus": 2, "Meals": 1}
