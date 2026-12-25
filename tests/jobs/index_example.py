"""A jobs index written by hand, and a search in it."""

from __future__ import annotations

import itertools
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from jobs.index import JobSource, record_row, save_labels, save_texts
from jobs.query import FILTERS
from jobs.query import JOBS as LOCAL
from lynxlib.core.clock import SystemClock
from lynxlib.documents import canonical_city, digest
from lynxlib.search.local import LocalIndex, LocalPage, search
from lynxlib.search.local_sync import LocalStore, micros

NOW = datetime.now(UTC)
_count = itertools.count()
FACTS = (
    "degree", "branches", "benefits", "shift", "travel", "relocation", "cgpa_min", "marks_min",
    "grad_years", "walk_in", "women", "closes_on", "industry", "key_duties", "key_needs",
    "fresher",
)  # fmt: skip

STATES = {
    "Bengaluru": "Karnataka", "Chennai": "Tamil Nadu", "Coimbatore": "Tamil Nadu",
    "Delhi": "Delhi", "Gurugram": "Haryana", "Hyderabad": "Telangana", "Jaipur": "Rajasthan",
    "Kochi": "Kerala", "Kolkata": "West Bengal", "Mumbai": "Maharashtra", "Noida": "Uttar Pradesh",
    "Pune": "Maharashtra", "Surat": "Gujarat", "Vadodara": "Gujarat",
}  # fmt: skip


def job(
    id: str, title: str, company: str = "Acme", location: str | None = "Pune", **over: Any
) -> Any:
    """A posting and its formatted text; `body=None` leaves the text out, `raw=True` unformatted."""
    days = over.pop("days", 10)
    at = NOW - timedelta(days=days)
    raw = over.pop("raw", False)
    level = over.pop("level", None)
    text: dict[str, Any] = {
        "body": f"## About\n\nText {next(_count)}", "employer": None, "summary": "", "skills": [],
        "category": "Software", "education": None, "said_type": None, "work_mode": None,
        "exp": (None, None), "said_pay": (None, None, None, None), "quality": "good",
        **dict.fromkeys(FACTS),
    }  # fmt: skip
    text.update({k: over.pop(k) for k in list(over) if k in text})
    row = {
        "id": id, "updated_at": at, "slug": company.lower().replace(" ", "-"),
        "company": company,
        "title": title, "url": f"https://jobs.example.com/{id}", "location": location,
        "remote": False, "job_type": None, "experience_level": None, "salary_min": None,
        "salary_max": None, "salary_currency": None, "salary_period": None,
        "posted_text": at.date().isoformat(), "first_seen_at": at, "active": True,
    }  # fmt: skip
    assert not set(over) - set(row), over
    row.update(over)
    body = text["body"]
    row["text_hash"] = digest(body) if body else None
    read = (
        (None,) * 2 + ([],) + (None,) * (11 + len(FACTS)) if raw
        else (text["employer"], text["summary"] or None, text["skills"], text["category"],
              text["education"], text["said_type"], text["work_mode"], *text["exp"],
              *text["said_pay"], text["quality"], *(text[name] for name in FACTS))
    )  # fmt: skip
    row["text"] = (row["text_hash"], None if raw else at, body, *read) if body else None
    return SimpleNamespace(**row, read_level=level)


def place(location: str) -> list[list[str]]:
    """The places the model would read in a location of these tests."""
    city = canonical_city(location.partition(",")[0])
    return [[city, STATES[city]]] if city else []


def build(path: Path, jobs: list[Any]) -> LocalIndex:
    building = path.with_name(f"{path.stem}-1.building")
    store = LocalStore(building, LOCAL, JobSource(), building=True)
    store.save([record_row(j) for j in jobs])
    texts = {j.text[0]: j.text for j in jobs if j.text}
    save_texts(store, [(t[0], micros(t[1]), *t[2:]) for t in texts.values()])
    dates, locations = {j.posted_text for j in jobs}, {j.location for j in jobs if j.location}
    save_labels(store, [("posted", raw, {"date": raw}) for raw in dates])
    save_labels(store, [("location", raw, {"places": place(raw)}) for raw in locations])
    levels = {j.title: j.read_level for j in jobs}
    save_labels(store, [("title", raw, {"title": raw, "level": v}) for raw, v in levels.items()])
    store.finish(NOW, changed=True)
    store.close()
    building.rename(building.with_suffix(".sqlite"))
    index = LocalIndex(path, LOCAL, SystemClock())
    assert index.refresh()
    return index


def find(index: LocalIndex, q: str = "", **sent: Any) -> LocalPage:
    """A search as the API makes it, with the filters as an address has them."""
    page = {k: sent.pop(k) for k in ("sort", "limit", "offset") if k in sent}
    given = {k: list(map(str, v if isinstance(v, list) else [v])) for k, v in sent.items()}
    filters = FILTERS.from_query(lambda name: given.pop(name, []))
    assert not given, "no such filter"
    return search(index, q, filters, **{"limit": 100, **page})
