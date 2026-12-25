"""What a search for jobs means: the words, filters and facets that are particular to jobs.

`lynxlib.search.local` does the searching; `JOBS` tells it how.
"""

from __future__ import annotations

import json
import re
import zlib
from collections.abc import Callable, Mapping
from datetime import timedelta, timezone
from typing import Any

from jobs.facts import DEGREES, LEVELS, SHIFTS
from lynxlib.core.errors import NotFound
from lynxlib.documents import canonical_city
from lynxlib.documents.places import CITY_NAMES
from lynxlib.search.filters import FilterDef, FilterSet
from lynxlib.search.local import (
    Facet,
    LocalIndex,
    LocalType,
    View,
    at_least,
    cards,
    doc_of,
    has_tags,
    name_contains,
    one_of,
    read_meta,
    similar,
    since,
)
from lynxlib.search.words import Vocabulary

# --- words ----------------------------------------------------------------------------------------

_JOINED = (
    ("c++", r"c\+\+", "cplusplus"),
    ("#", r"\bc ?#", "csharp"),
    ("#", r"\bf#", "fsharp"),
    ("net", r"(?:(?<![a-z0-9])|(?<=\basp)|(?<=\bvb)|(?<=\bado))\.net\b|\bdot ?net\b", "dotnet"),
    ("js", r"\bnode[ .]?js\b", "nodejs"),
    ("js", r"\breact[ .]?js\b", "react"),
    ("js", r"\bvue[ .]?js\b", "vue"),
    ("js", r"\bnext[ .]js\b", "nextjs"),
    ("js", r"\bangular[ .]?js\b", "angular"),
    ("end", r"\bfront[ -]end\b", "frontend"),
    ("end", r"\bback[ -]end\b", "backend"),
    ("stack", r"\bfull[ -]stack\b", "fullstack"),
    ("bi", r"\bpower ?bi\b", "powerbi"),
    ("pl/sql", r"\bpl/sql\b", "plsql"),
    ("ci/cd", r"\bci/cd\b", "cicd"),
    ("r&d", r"\br&d\b", "rnd"),
    ("e-commerce", r"\be-commerce\b", "ecommerce"),
)
# Phrases that mean the same; each finds the others.
_SYNONYMS = """
sde|swe|software engineer|software developer|software development engineer
ml|machine learning
ai|artificial intelligence
genai|generative ai|gen ai
llm|large language model
nlp|natural language processing
hr|human resources|human resource
qa|quality assurance|software tester|test engineer|sdet
ba|business analyst
js|javascript
ts|typescript
node|nodejs
golang|go
k8s|kubernetes
postgres|postgresql
gcp|google cloud
aws|amazon web services
sre|site reliability engineer
dba|database administrator
bi|business intelligence
powerbi|microsoft powerbi
etl|extract transform load
dev|developer
mgr|manager
sr|senior
jr|junior
asst|assistant
exec|executive
engg|engineering
admin|administrator
rep|representative
intern|internship
ui|user interface
ux|user experience
bde|business development executive
bdm|business development manager
kam|key account manager
pm|project manager|product manager
ta|talent acquisition
ca|chartered accountant
fp a|financial planning analysis
scm|supply chain management
cto|chief technology officer
cfo|chief financial officer
ml engineer|machine learning engineer
mis|management information system
hvac|heating ventilation
rtl|register transfer level
dv|design verification
tcs|tata consultancy services
"""
_STOP = (
    "a an the in at on of for to with and or as by from near me my i job jobs vacancy "
    "vacancies opening openings hiring position positions role roles work career careers "
    "looking want need find search india indian based location experience experienced exp "
    "years year yrs"
)
# Words that set a filter rather than search the text.
_MEANT = {
    "work from home": ("work_mode", "remote"),
    "wfh": ("work_mode", "remote"),
    "remote": ("work_mode", "remote"),
    "remotely": ("work_mode", "remote"),
    "hybrid": ("work_mode", "hybrid"),
    "onsite": ("work_mode", "onsite"),
    "on site": ("work_mode", "onsite"),
    "work from office": ("work_mode", "onsite"),
    "full time": ("job_type", "full_time"),
    "fulltime": ("job_type", "full_time"),
    "part time": ("job_type", "part_time"),
    "parttime": ("job_type", "part_time"),
    "fresher": ("fresher", True),
    "freshers": ("fresher", True),
    "entry level": ("fresher", True),
}
# "remote sensing" and "hybrid cloud" are kinds of work, not places of work.
_UNLESS = {
    "remote": "sensing control monitoring infrastructure desktop support",
    "hybrid": "cloud mobile app apps application applications vehicle vehicles infrastructure",
}
_YEARS = re.compile(
    r"(?<![\d.])(\d{1,2})(?:\.\d)? ?(?:\+|plus)? ?(?:(?:-|–|to) ?\d{1,2} ?\+? ?)?"
    r"(?:years?|yrs?|yoe)\b(?: of)?(?: experienced?| exp\b)?"
)
WORDS = Vocabulary(
    joined=_JOINED,
    stop=frozenset(_STOP.split()),
    synonyms=tuple(tuple(line.split("|")) for line in _SYNONYMS.split("\n") if line),
    meant=_MEANT,
    unless={word: frozenset(after.split()) for word, after in _UNLESS.items()},
    numbers=((_YEARS, "exp"),),
)

# Skills looked for in a text the model has not read yet. Words with an everyday meaning are left
# out ("go", "excel", "spring"), and the model's own list replaces these.
_SKILLS = """Java|Python|JavaScript|TypeScript|C++|C#|.NET|PHP|Ruby on Rails|Golang|Kotlin|Scala|
Perl|MATLAB|SQL|PL/SQL|MySQL|PostgreSQL|MongoDB|Oracle Database|SQL Server|Redis|Cassandra|
Elasticsearch|React|Angular|Vue.js|Node.js|Next.js|jQuery|HTML|CSS|Django|Flask|FastAPI|
Spring Boot|Hibernate|Microservices|REST API|GraphQL|Kafka|RabbitMQ|AWS|Azure|Google Cloud|GCP|
Docker|Kubernetes|Terraform|Ansible|Jenkins|CI/CD|Git|Linux|DevOps|Selenium|JUnit|Postman|JIRA|
Agile|Scrum|Machine Learning|Deep Learning|NLP|Computer Vision|TensorFlow|PyTorch|Pandas|NumPy|
Generative AI|LLM|Apache Spark|PySpark|Hadoop|Hive|Airflow|Snowflake|Databricks|ETL|Data Modeling|
Power BI|Tableau|Looker|Microsoft Excel|MS Excel|Android|iOS|Flutter|React Native|Salesforce|
ServiceNow|Workday|SAP|SAP ABAP|SAP FICO|SAP MM|SAP SD|SAP HANA|AutoCAD|SolidWorks|CATIA|ANSYS|
Revit|PLC|SCADA|Verilog|SystemVerilog|VHDL|UVM|RTL Design|Embedded C|RTOS|PCB Design|Six Sigma|
Tally|GST|TDS|Taxation|Bank Reconciliation|Accounts Payable|Accounts Receivable|Payroll|IFRS|
Financial Modeling|Lead Generation|Cold Calling|CRM|Digital Marketing|SEO|SEM|Google Analytics|
Content Writing|Photoshop|Figma|Adobe Illustrator|Talent Acquisition|Medical Coding|ICD-10|GMP|
HPLC|Pharmacovigilance|Clinical Trials|Supply Chain Management|Logistics|Procurement|Cyber Security|
SIEM|Networking|CCNA|VMware|Active Directory|Shell Scripting|PowerShell|Unix|Data Structures"""
SKILLS = WORDS.phrases(" ".join(raw.split()) for raw in _SKILLS.split("|"))

# --- filters --------------------------------------------------------------------------------------

JOB_TYPES = ("full_time", "part_time", "contract", "internship", "temporary")
WORK_MODES = ("onsite", "hybrid", "remote")
INDIA = timezone(timedelta(hours=5, minutes=30))
# Of `texts`, shown on a posting's page and not on its card.
_DETAILS = (
    "education", "degree", "branches", "benefits", "shift", "travel", "relocation", "cgpa_min",
    "marks_min", "grad_years", "walk_in", "women", "key_duties", "key_needs",
)  # fmt: skip
_LISTS = ("branches", "benefits", "grad_years", "key_duties", "key_needs")
_FLAGS = ("travel", "relocation", "walk_in", "women")


def _letters(text: str) -> str:
    return re.sub(r"[^a-z]", "", text.lower())


def _codes(allowed: tuple[str, ...]) -> Callable[[list[str]], list[str]]:
    """ "Full-time" and "full time" are "full_time"."""
    known = {_letters(code): code for code in allowed}

    def read(values: list[str]) -> list[str]:
        if any(_letters(v) not in known for v in values):
            raise ValueError(f"of {', '.join(allowed)}")
        return [known[_letters(v)] for v in values]

    return read


def _within(low: int, high: int) -> Callable[[int], int]:
    def read(value: int) -> int:
        if not low <= value <= high:
            raise ValueError(f"from {low} to {high}")
        return value

    return read


def _short[T: (str, list[str])](value: T) -> T:
    texts = [value] if isinstance(value, str) else value
    if len(texts) > 20 or any(len(v) > 120 for v in texts):
        raise ValueError("at most 20 texts, each of at most 120 characters")
    return value


def _offers(benefits: list[str], view: View) -> int:
    known, found = view.index.folded["benefits"], view.index.full
    for name in benefits:
        found &= known.get(name.casefold(), 0)
    return found


def _located(place: str, view: View) -> int:
    sql = "SELECT doc AS d FROM records WHERE instr(lower(location), ?)"
    city = canonical_city(place)

    def make() -> int:
        return view.docs(sql, place.lower()) | (view.index.values("city").get(city, 0))

    return view.index.cached("location", place.casefold(), make)


def _at_level(level: str, view: View) -> int:
    """Boards write a level in many ways: its letters are compared."""
    if not (letters := _letters(level)):  # "3-5" names none, and would otherwise find them all
        return 0
    return view.docs(
        "SELECT doc AS d FROM records WHERE level IS NOT NULL AND instr(level_key, ?)", letters
    )


def _remote(wanted: bool, view: View) -> int:
    remote = view.index.values("work_mode").get("remote", 0)
    return remote if wanted else view.index.full & ~remote


def _open_to(years: int, view: View) -> int:
    """Jobs for someone with this much experience. A job that states no years is left out, except
    one a fresher could take for someone with up to two."""
    s = view.index
    known = capped = enough = room = 0
    for least, found in s.values("exp_min").items():
        known |= found
        enough |= found if least <= years else 0
    for most, found in s.values("exp_max").items():
        capped |= found
        room |= found if most >= years else 0
    fits = enough & (room | (s.full & ~capped))
    return fits | (_fresher(True, view) or 0) & ~known if years <= 2 else fits


def _fresher(wanted: bool, view: View) -> int | None:
    return view.index.values("fresher").get(1, 0) if wanted else None


def _flagged(column: str) -> Callable[[bool, View], int]:
    """Jobs that say so; one that says nothing is in neither set."""
    return lambda wanted, view: view.index.values(column).get("true" if wanted else "false", 0)


def _out_of_ten(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        number = -1.0
    if not 0 <= number <= 10:
        raise ValueError("a number from 0 to 10")
    return number


def _cgpa_enough(cgpa: float, view: View) -> int:
    """Without those that ask for more. Few jobs name a CGPA, so one that names none stays."""
    too_high = 0
    for least, found in view.index.values("cgpa_min").items():
        too_high |= found if least > cgpa else 0
    return view.index.full & ~too_high


def _closing(days: int, view: View) -> int:
    """The last day to apply is today or at most so many days away."""
    today = view.now.astimezone(INDIA).date().toordinal()
    return view.index.at_least("closes", today) & ~view.index.at_least("closes", today + days + 1)


def _recent(days: int, view: View) -> int:
    return view.index.since((view.now - timedelta(days=days)).timestamp())


FILTERS = FilterSet(
    (
        FilterDef(
            "company",
            "names",
            "Company name contains any of these texts",
            local=name_contains,
            read=_short,
        ),
        FilterDef("location", "str", "Location contains this text", local=_located, read=_short),
        FilterDef(
            "city",
            "names",
            "In any of these cities",
            local=one_of("city", canonical_city),
            read=_short,
        ),
        FilterDef(
            "category", "names", "Any of these kinds of work", local=one_of("category"), read=_short
        ),
        FilterDef(
            "job_type",
            "str_list",
            f"Any of {', '.join(JOB_TYPES)}",
            local=one_of("job_type"),
            read=_codes(JOB_TYPES),
        ),
        FilterDef(
            "work_mode",
            "str_list",
            f"Any of {', '.join(WORK_MODES)}",
            local=one_of("work_mode"),
            read=_codes(WORK_MODES),
        ),
        FilterDef(
            "experience_level", "str", "The board's own label for it", local=_at_level, read=_short
        ),
        FilterDef("skills_all", "str_list", "Must list all of these", local=has_tags, read=_short),
        FilterDef("remote", "bool", "Only remote or only on-site", local=_remote),
        FilterDef(
            "country",
            "str",
            "Two-letter country code",
            local=lambda code, _view: None if code.upper() == "IN" else 0,
        ),
        FilterDef(
            "min_salary",
            "int",
            "The top salary is at least this, in rupees a year",
            local=lambda least, view: at_least("pay_top")(least, view) if least else None,
            read=_within(0, 10**9),
        ),
        FilterDef(
            "posted_after", "date", "Posted on or after this ISO date (YYYY-MM-DD)", local=since
        ),
        FilterDef(
            "posted_days",
            "int",
            "Posted in the last so many days",
            local=_recent,
            read=_within(0, 3650),
        ),
        FilterDef(
            "site",
            "str",
            "Site slug",
            local=lambda slug, view: view.docs("SELECT doc AS d FROM records WHERE site = ?", slug),
            read=_short,
        ),
        FilterDef(
            "exp", "int", "Years of experience of the seeker", local=_open_to, read=_within(0, 60)
        ),
        FilterDef("fresher", "bool", "Open to people without experience", local=_fresher),
        FilterDef(
            "level",
            "names",
            f"Any of {', '.join(LEVELS)}, by the title",
            local=one_of("level"),
            read=_short,
        ),
        FilterDef(
            "industry",
            "names",
            "The employer is in any of these industries",
            local=one_of("industry"),
            read=_short,
        ),
        FilterDef(
            "degree",
            "str_list",
            f"The lowest degree asked for is any of {', '.join(DEGREES)}",
            local=one_of("degree"),
            read=_codes(DEGREES),
        ),
        FilterDef(
            "branch",
            "names",
            "Names any of these branches of study",
            local=one_of("branch"),
            read=_short,
        ),
        FilterDef(
            "grad_year",
            "str_list",
            "Open to those who pass out in any of these years",
            local=one_of("grad_year"),
            read=_short,
        ),
        FilterDef(
            "cgpa",
            "str",
            "The seeker's CGPA out of 10: leaves out jobs that ask for more",
            local=_cgpa_enough,
            read=_out_of_ten,
        ),
        FilterDef(
            "shift",
            "str_list",
            f"Any of {', '.join(SHIFTS)}",
            local=one_of("shift"),
            read=_codes(SHIFTS),
        ),
        FilterDef(
            "benefits", "names", "Offers every one of these benefits", local=_offers, read=_short
        ),
        FilterDef(
            "travel", "bool", "The job needs travel, or says it has none", local=_flagged("travel")
        ),
        FilterDef(
            "relocation",
            "bool",
            "The employer helps with relocation, or says it does not",
            local=_flagged("relocation"),
        ),
        FilterDef("walk_in", "bool", "Has a walk-in interview", local=_flagged("walk_in")),
        FilterDef(
            "women",
            "bool",
            "Only for women, prefers them, or for their return to work",
            local=_flagged("women"),
        ),
        FilterDef("salary_shown", "bool", "States its pay", local=_flagged("salary_shown")),
        FilterDef(
            "closing_days",
            "int",
            "The last day to apply is within so many days",
            local=_closing,
            read=_within(0, 366),
        ),
    )
)

NCR = ("Delhi", "Gurugram", "Noida", "Greater Noida", "Ghaziabad", "Faridabad")

JOBS = LocalType(
    filters=FILTERS,
    words=WORDS,
    facets=(
        Facet("city", many=True, aliases=CITY_NAMES, wide={"ncr": NCR, "delhi ncr": NCR}),
        Facet("category"),
        Facet("job_type"),
        Facet("work_mode"),
        Facet("level"),
        Facet("industry"),
        Facet("degree"),
        Facet("branch", many=True),
        Facet("grad_year", many=True),
        Facet("shift"),
        Facet("benefits", many=True),
        *(Facet(name) for name in ("travel", "relocation", "walk_in", "women", "salary_shown")),
    ),
    spread="company",
    tags="skill",
    groups=("exp_min", "exp_max", "fresher", "cgpa_min"),
    ranked=("pay_top", "closes"),
    sorts={"salary": "pay"},
)

# --- one job, totals ------------------------------------------------------------------------------


def _closeness(a: Mapping[str, Any], b: Mapping[str, Any]) -> float:
    near = 0.3 * bool(set(a["city"].split("|")) & set(b["city"].split("|")))
    if a["exp_min"] is not None and b["exp_min"] is not None:
        near += 0.2 * (abs(a["exp_min"] - b["exp_min"]) <= 2)
    return near


def _shown(name: str, value: Any) -> Any:
    if name in _LISTS:
        return json.loads(value or "[]")
    return bool(value) if name in _FLAGS and value is not None else value


def get_job(index: LocalIndex, job_id: str) -> dict[str, Any]:
    """A posting in full. Every posting of a merged job finds that job."""
    with index.use() as view:
        doc = doc_of(view, job_id)
        found = cards(view.con, [doc]) if doc is not None else []
        if doc is None or not found:
            raise NotFound("job not found")
        job = found[0]
        level, body, *details = view.con.execute(
            f"SELECT r.level, t.body, {', '.join(f't.{name}' for name in _DETAILS)} FROM records r"
            " LEFT JOIN texts t ON t.hash = r.text_hash WHERE r.id = ?",
            (job["id"],),
        ).fetchone()
        job["description"] = zlib.decompress(body).decode() if body else None
        job |= {name: _shown(name, v) for name, v in zip(_DETAILS, details, strict=True)}
        job["experience_level"] = level
        job["similar"] = similar(view, doc, closeness=_closeness)
        return job


def stats(index: LocalIndex) -> dict[str, Any]:
    with index.use() as view:
        day_ago = (view.now - timedelta(days=1)).timestamp()
        added = view.docs("SELECT id AS d FROM docs WHERE active AND first_seen >= ?", day_ago)
        companies = view.con.execute("SELECT count(DISTINCT company) FROM docs WHERE active")
        return {
            "jobs": view.index.live.bit_count(),
            "companies": companies.fetchone()[0],
            "added_today": added.bit_count(),
            "synced_at": read_meta(view.con).get("synced_at"),
        }
