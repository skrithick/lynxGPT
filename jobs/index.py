"""What the jobs index is made of: postings, their texts and the employers' names, and how the
postings of one job become one result."""

from __future__ import annotations

import json
import re
import sqlite3
import zlib
from collections import Counter
from collections.abc import Iterator, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import batched, groupby
from typing import Any

from sqlalchemy import text as sql

from jobs.labels import place_text, posted_on
from jobs.models import Job
from jobs.normalize import is_clickbait
from jobs.query import JOBS, WORDS
from jobs.settings import JobSettings
from jobs.titles import cut_from
from lynxlib.core.clock import Clock
from lynxlib.db import Database
from lynxlib.documents import canonical_city, fold
from lynxlib.search.local_sync import (
    LocalDoc,
    LocalSource,
    LocalStore,
    LocalSync,
    marks,
    micros,
    sync_local,
)

TEXTS_PAGE = 500
QUALITY = {"good": 1.0, "raw": 0.95, "thin": 0.78}
NEW_FOR_S = 3 * 86400

_COLUMNS = (
    "site", "raw_company", "text_hash", "title", "url", "location", "remote", "job_type", "level",
    "level_key", "salary_min", "salary_max", "salary_currency", "salary_period", "posted_text",
    "first_seen", "active",
)  # fmt: skip
_SCHEMA = """
CREATE INDEX records_text ON records (text_hash);
CREATE INDEX records_site ON records (site, raw_company);
CREATE INDEX records_place ON records (location, doc);
CREATE INDEX records_level ON records (level, level_key, doc) WHERE level IS NOT NULL;
CREATE INDEX records_unnamed ON records (site, raw_company) WHERE family IS NULL;
CREATE TABLE texts (
    hash TEXT PRIMARY KEY, formatted INTEGER, body BLOB, company TEXT, summary TEXT, skills TEXT,
    category TEXT, education TEXT, job_type TEXT, work_mode TEXT, experience_min REAL,
    experience_max REAL, salary_min REAL, salary_max REAL, salary_currency TEXT,
    salary_period TEXT, quality TEXT, degree TEXT, branches TEXT, benefits TEXT, shift TEXT,
    travel INTEGER, relocation INTEGER, cgpa_min REAL, marks_min REAL, grad_years TEXT,
    walk_in INTEGER, women INTEGER, closes_on TEXT, industry TEXT,
    key_duties TEXT, key_needs TEXT, title TEXT, level TEXT, fresher INTEGER
);
CREATE TABLE labels (kind TEXT, raw TEXT, answer TEXT, PRIMARY KEY (kind, raw)) WITHOUT ROWID;
CREATE TABLE employers (key TEXT PRIMARY KEY, name TEXT, industry TEXT) WITHOUT ROWID;
CREATE TABLE touched (site TEXT, raw_company TEXT, PRIMARY KEY (site, raw_company)) WITHOUT ROWID;
"""

_JOBS = sql("""
    SELECT j.id, j.updated_at, s.slug, j.company, j.text_hash, j.title, j.url, j.location,
        j.remote, j.job_type, j.experience_level, j.salary_min, j.salary_max, j.salary_currency,
        j.salary_period, j.posted_text, j.first_seen_at, j.is_active AS active
    FROM jobs j JOIN sites s ON s.id = j.site_id
    WHERE j.id = ANY(CAST(:ids AS text[]))
""")
_FORMATTED = sql("SELECT hash, formatted_at FROM job_texts WHERE formatted_at > :since")
_TEXT_COLUMNS = (
    "company, summary, skills, category, education, job_type, work_mode, experience_min,"
    " experience_max, salary_min, salary_max, salary_currency, salary_period, quality, degree,"
    " branches, benefits, shift, travel, relocation, cgpa_min, marks_min, grad_years, walk_in,"
    " women, closes_on, industry, key_duties, key_needs, title, level, fresher"
)
LISTS = frozenset(
    ["skills", "branches", "benefits", "grad_years", "key_duties", "key_needs"]
)  # kept as JSON
_TEXT_NAMES = _TEXT_COLUMNS.split(", ")
_TEXT_WIDTH = len(_TEXT_NAMES) + 3  # with the hash, the time and the body
_TEXTS = sql(f"""
    SELECT hash, formatted_at,
        CASE WHEN formatted_at IS NULL OR quality = 'spam' THEN '' ELSE body END, {_TEXT_COLUMNS}
    FROM job_texts WHERE hash = ANY(CAST(:hashes AS text[]))
""")
_LABELS = sql("SELECT kind, raw, answer FROM job_labels WHERE created_at > :since")
# The column of `records` that holds the wording of each kind.
_LABELLED = {
    "posted": "posted_text", "location": "location", "company": "raw_company", "title": "title"
}  # fmt: skip


def record_row(r: Any) -> tuple[object, ...]:
    """A posting as `records` holds it. Its family is settled later, by the board's texts."""
    return (
        r.id, r.updated_at, None, JOBS.title_key(r.title), r.slug, r.company, r.text_hash, r.title,
        r.url, r.location, r.remote, r.job_type, r.experience_level,
        re.sub(r"[^a-z]", "", (r.experience_level or "").lower()), _number(r.salary_min),
        _number(r.salary_max), r.salary_currency, r.salary_period, r.posted_text,
        _seconds(r.first_seen_at), r.active,
    )  # fmt: skip


class JobSource(LocalSource):
    version = "6"
    table = Job.__table__  # type: ignore[assignment]
    columns = _COLUMNS
    schema = _SCHEMA

    async def fetch(self, s: Any, ids: list[str]) -> list[tuple[object, ...]]:
        return [record_row(r) for r in (await s.execute(_JOBS, {"ids": ids})).all()]

    async def more(self, s: Any, store: LocalStore, since: datetime) -> int:
        missing = await store.run(missing_texts, store)
        await self._texts(s, store, await store.run(reuse_texts, store, missing))
        formatted = (await s.execute(_FORMATTED, {"since": since})).all()
        newer = await store.run(outdated_texts, store, formatted)
        await self._texts(s, store, newer)
        labels = (await s.execute(_LABELS, {"since": since})).all()
        await store.run(save_labels, store, labels)
        return len(missing) + len(newer) + len(labels)

    async def _texts(self, s: Any, store: LocalStore, hashes: list[str]) -> None:
        for page in batched(hashes, TEXTS_PAGE):
            rows = (await s.execute(_TEXTS, {"hashes": list(page)})).all()
            await store.run(save_texts, store, [(r[0], micros(r[1]), *r[2:]) for r in rows])

    def settle(self, store: LocalStore) -> None:
        """Give each posting its employer's name: the one most texts of the board agree on, since
        a board may only know a tenant code, and one spelling for all boards of an employer. Then
        put those with the same clean title together."""
        con = store.con
        # `fetch` leaves the family of what is new or changed open.
        con.execute(
            "INSERT OR IGNORE INTO touched SELECT DISTINCT site, raw_company FROM records"
            " WHERE family IS NULL"
        )
        votes: dict[tuple[str, str], Counter[str]] = {}
        # CROSS JOIN: from the few touched boards to their jobs, whatever the planner thinks.
        for site, raw, name, n in con.execute(
            "SELECT j.site, j.raw_company, t.company, count(*) FILTER (WHERE j.active)"
            " FROM touched x CROSS JOIN records j"
            " ON j.site = x.site AND j.raw_company = x.raw_company"
            " LEFT JOIN texts t ON t.hash = j.text_hash GROUP BY 1, 2, 3"
        ):
            votes.setdefault((site, raw), Counter())[name or ""] += n
        known = {
            raw: json.loads(answer).get("name", raw)
            for raw, answer in con.execute("SELECT raw, answer FROM labels WHERE kind = 'company'")
        }
        read = set(known.values())
        employers: set[str] = set()
        # The largest first: its spelling becomes the employer's.
        for (site, raw), names in sorted(votes.items(), key=lambda v: (-v[1].total(), v[0])):
            name = _employer(known.get(raw, raw), names)
            key = company_key(name)
            employers.add(key)
            con.execute("INSERT OR IGNORE INTO employers (key, name) VALUES (?, ?)", (key, name))
            if name in read:  # better than the site's spelling, which was there first
                (now,) = con.execute("SELECT name FROM employers WHERE key = ?", (key,)).fetchone()
                if now not in read:
                    con.execute("UPDATE employers SET name = ? WHERE key = ?", (name, key))
                    store.touch("family = ?", [key])
            where = "site = ? AND raw_company = ? AND family IS NOT ?"
            moved = [
                i for (i,) in con.execute(f"SELECT id FROM records WHERE {where}", (site, raw, key))
            ]
            for ids in batched(moved, 10_000):
                chosen = f"id IN ({marks(ids)})"
                store.touch(chosen, ids)
                con.execute(f"UPDATE records SET family = ? WHERE {chosen}", (key, *ids))
                store.touch(chosen, ids)
        con.execute("DELETE FROM touched")
        for key in employers:
            said = con.execute(
                "SELECT t.industry, count(*) FROM records j JOIN texts t ON t.hash = j.text_hash"
                " WHERE j.family = ? AND t.industry IS NOT NULL GROUP BY 1",
                (key,),
            )
            industry = _agreed(dict(said))
            changed = con.execute(
                "UPDATE employers SET industry = ? WHERE key = ? AND industry IS NOT ?",
                (industry, key, industry),
            )
            if changed.rowcount:
                store.touch("family = ?", [key])
        moved_to = {
            i: key
            for i, was, raw, read, label in con.execute(
                "SELECT j.id, j.title_key, j.title, t.title, l.answer FROM dirty x"
                " CROSS JOIN records j ON j.family = x.family AND j.title_key = x.title_key"
                " LEFT JOIN texts t ON t.hash = j.text_hash"
                " LEFT JOIN labels l ON l.kind = 'title' AND l.raw = j.title"
            )
            if (key := JOBS.title_key(_title(raw, read, None, label)[0])) != was
        }
        con.executemany(
            "UPDATE records SET title_key = ? WHERE id = ?", [(k, i) for i, k in moved_to.items()]
        )
        for ids in batched(moved_to, 10_000):
            store.touch(f"id IN ({marks(ids)})", ids)

    def docs(self, con: sqlite3.Connection) -> Iterator[LocalDoc]:
        cursor = con.cursor()
        cursor.row_factory = sqlite3.Row
        rows = cursor.execute(
            "SELECT j.*, e.name AS company, t.hash AS known, t.formatted, t.summary, t.skills,"
            " t.category, t.job_type AS said_type, t.work_mode, t.experience_min, t.experience_max,"
            " t.salary_min AS said_min, t.salary_max AS said_max,"
            " t.salary_currency AS said_currency, t.salary_period AS said_period, t.quality,"
            " t.degree, t.branches, t.benefits, t.shift, t.travel, t.relocation,"
            " t.cgpa_min, t.grad_years, t.walk_in, t.women, t.closes_on, t.title AS read_title,"
            " t.level AS read_level, t.fresher, e.industry, n.answer AS titled, p.answer AS placed,"
            " d.answer AS dated"
            " FROM dirty x CROSS JOIN records j ON j.family = x.family"
            " AND j.title_key = x.title_key JOIN employers e ON e.key = j.family"
            " LEFT JOIN texts t ON t.hash = j.text_hash"
            " LEFT JOIN labels n ON n.kind = 'title' AND n.raw = j.title"
            " LEFT JOIN labels p ON p.kind = 'location' AND p.raw = j.location"
            " LEFT JOIN labels d ON d.kind = 'posted' AND d.raw = j.posted_text"
            # A text that waits for the model has nothing to show or filter by yet.
            " WHERE (j.text_hash IS NULL OR t.formatted IS NOT NULL)"
            " AND t.quality IS NOT 'spam' ORDER BY x.family, x.title_key, j.id"
        )
        for _, group in groupby(rows, key=lambda r: (r["family"], r["title_key"])):
            for same in _repeats(list(group)):
                yield _doc(same)

    def tidy(self, con: sqlite3.Connection) -> None:
        con.execute(
            "DELETE FROM texts WHERE NOT EXISTS (SELECT 1 FROM records j WHERE j.text_hash = hash)"
        )


def max_age(settings: JobSettings) -> timedelta:
    """An index not synced for longer is built anew: it could miss jobs that were removed and then
    deleted."""
    return timedelta(days=max(settings.jobs_removed_keep_days, 1)) / 2


async def sync_index(
    db: Database, settings: JobSettings, clock: Clock, *, rebuild: bool = False
) -> LocalSync:
    path, oldest = settings.jobs_index_path, max_age(settings)
    return await sync_local(db, path, JOBS, JobSource(), clock, max_age=oldest, rebuild=rebuild)


# --- texts ----------------------------------------------------------------------------------------


def missing_texts(store: LocalStore) -> list[str]:
    rows = store.con.execute(
        "SELECT DISTINCT text_hash FROM records j WHERE text_hash IS NOT NULL"
        " AND NOT EXISTS (SELECT 1 FROM texts t WHERE t.hash = j.text_hash)"
    )
    return [h for (h,) in rows]


def outdated_texts(store: LocalStore, listed: Sequence[Any]) -> list[str]:
    have = dict(store.con.execute("SELECT hash, formatted FROM texts")) if listed else {}
    return [h for h, at in listed if h in have and have[h] != micros(at)]


def reuse_texts(store: LocalStore, hashes: list[str]) -> list[str]:
    """Take texts from the index being replaced; what it lacks is returned. `outdated_texts`
    then finds those formatted since."""
    left: list[str] = []
    for page in batched(hashes, TEXTS_PAGE):
        found = {t[0] for t in _old_texts(store, page)}
        left += [h for h in page if h not in found]
    return left


def _old_texts(store: LocalStore, hashes: Sequence[str]) -> list[Sequence[Any]]:
    if not store.old:
        return []
    try:
        rows = store.old.execute(
            f"SELECT hash, formatted, body, {_TEXT_COLUMNS} FROM texts"
            f" WHERE hash IN ({marks(hashes)})",
            hashes,
        ).fetchall()
        texts: list[Sequence[Any]] = [
            (h, at, zlib.decompress(body).decode() if body else "",
             *(json.loads(v) if v and name in LISTS else v
               for name, v in zip(_TEXT_NAMES, rest, strict=True)))
            for h, at, body, *rest in rows
        ]  # fmt: skip
    except (sqlite3.DatabaseError, zlib.error, ValueError):  # damaged, or another version's
        store.old.close()
        store.old = None
        return []
    save_texts(store, texts)
    return texts


def save_texts(store: LocalStore, rows: Sequence[Sequence[Any]]) -> None:
    with store.writing() as con:
        con.executemany(
            f"INSERT OR REPLACE INTO texts VALUES ({marks(_TEXT_WIDTH)})", map(_read, rows)
        )
        hashes = [r[0] for r in rows]
        chosen = f"text_hash IN ({marks(hashes)})"
        con.execute(
            "INSERT OR IGNORE INTO touched SELECT site, raw_company FROM records"
            f" WHERE family IS NOT NULL AND {chosen}",
            hashes,
        )
        store.touch(chosen, hashes)


def _seconds(at: datetime | None) -> int | None:
    return None if at is None else int(at.timestamp())


def _number(v: Decimal | float | None) -> float | None:
    return None if v is None else float(v)


def _fact(v: Any) -> Any:
    """A column's value as SQLite holds it."""
    if isinstance(v, list | tuple):
        return json.dumps(list(v), ensure_ascii=False)
    if isinstance(v, date):
        return v.isoformat()
    return float(v) if isinstance(v, Decimal) else v


def _read(row: Sequence[Any]) -> tuple[object, ...]:
    """A row for `texts`."""
    hash_, formatted, body, *facts = row
    return (hash_, formatted, zlib.compress(body.encode()) if body else None, *map(_fact, facts))


def save_labels(store: LocalStore, rows: Sequence[Any]) -> None:
    """Keep what the model made of short texts, and have the docs made again that use them."""
    with store.writing() as con:
        con.executemany(
            "INSERT OR REPLACE INTO labels VALUES (?, ?, ?)",
            [(kind, raw, json.dumps(answer, ensure_ascii=False)) for kind, raw, answer in rows],
        )
        for kind, column in _LABELLED.items():
            for raws in batched([raw for k, raw, _ in rows if k == kind], 10_000):
                chosen = f"{column} IN ({marks(raws)})"
                store.touch(chosen, raws)
                if kind == "company":
                    con.execute(
                        "INSERT OR IGNORE INTO touched SELECT DISTINCT site, raw_company"
                        f" FROM records WHERE family IS NOT NULL AND {chosen}",
                        raws,
                    )


# --- from postings to a doc -----------------------------------------------------------------------

_LEGAL = frozenset(
    WORDS.tokens(
        "pvt private ltd limited llp llc inc incorporated corp corporation co plc gmbh india"
    )
)


def company_key(name: str) -> str:
    words = [w for w in WORDS.tokens(name) if w not in _LEGAL]
    return " ".join(words) or fold(name).strip()


def _employer(raw: str, names: Counter[str]) -> str:
    """The name most texts give, when at least three speak and more than half of them agree."""
    by_key: dict[str, Counter[str]] = {}
    for name, n in names.items():
        if name:
            by_key.setdefault(company_key(name), Counter())[name] += n
    said = sum(c.total() for c in by_key.values())
    if said < 3:
        return raw
    key, spellings = max(by_key.items(), key=lambda kv: (kv[1].total(), kv[0]))
    if key == company_key(raw) or spellings.total() * 2 <= said:
        return raw
    return max(spellings.items(), key=lambda kv: (kv[1], kv[0]))[0]


def _agreed(industries: dict[str, int]) -> str | None:
    """The industry that two thirds of an employer's texts give it, else none."""
    name, n = max(industries.items(), key=lambda kv: (kv[1], kv[0]), default=("", 0))
    return name if n and 3 * n >= 2 * sum(industries.values()) else None


def _repeats(jobs: list[sqlite3.Row]) -> Iterator[list[sqlite3.Row]]:
    """Postings of one employer and title with the same text and place are one job."""
    groups: dict[tuple[str, str], list[sqlite3.Row]] = {}
    for job in jobs:
        groups.setdefault((job["text_hash"] or "", _location(job)[0] or ""), []).append(job)
    yield from groups.values()


def _title(
    raw: str, read: str | None, level: str | None, label: str | None
) -> tuple[str, str | None]:
    """A posting's clean title and its seniority. Many share a text, which was read with the title
    of one: that is only this one's when it is a part of it and there is no label."""
    if label:
        answer = json.loads(label)
        return answer.get("title", raw), answer.get("level")
    return (read, level) if read and cut_from(read, raw) else (raw, None)


def _location(job: sqlite3.Row) -> tuple[str | None, list[str]]:
    """Where a job is, in one form for all, and its cities."""
    places = json.loads(job["placed"] or "{}").get("places")
    if places is None:  # not read
        return job["location"], []
    return place_text(places), [canonical_city(c) or c for c, _ in places if c]


def _posted(job: sqlite3.Row) -> tuple[date | None, bool]:
    seen = datetime.fromtimestamp(job["first_seen"], UTC).date()
    return posted_on(json.loads(job["dated"] or "{}"), seen)


_A_YEAR = {"year": 1, "month": 12, "week": 52, "day": 260, "hour": 2080}


def yearly(amount: float | None, currency: str | None, period: str | None) -> int | None:
    """Rupees a year, or None for another currency or an amount no job pays."""
    if amount is None or currency != "INR":
        return None
    total = amount * _A_YEAR.get(period or "year", 1)
    return int(total) if 20_000 <= total <= 100_000_000 else None


def _rupees(n: float) -> str:
    """Digits grouped the Indian way: 1,50,000."""
    digits = str(round(n))
    head, tail = digits[:-3], digits[-3:]
    return re.sub(r"(?<=\d)(?=(?:\d\d)+$)", ",", head) + "," + tail if head else tail


def salary_text(
    low: float | None, high: float | None, currency: str | None, period: str | None
) -> str | None:
    """ "₹6 LPA", "₹25,000 a month", "up to USD 90,000 a year"."""
    top = high if high is not None else low
    if top is None:
        return None
    unit = f" a {period}" if period else ""
    if currency == "INR" and period == "year" and top >= 100_000:
        size, unit = (10_000_000, " crore a year") if top >= 10_000_000 else (100_000, " LPA")

        def show(n: float) -> str:
            return f"{n / size:.2f}".rstrip("0").rstrip(".")
    elif currency == "INR":
        show = _rupees
    else:

        def show(n: float) -> str:
            return f"{n:,.0f}"

    sign = "₹" if currency == "INR" else f"{currency} " if currency else ""
    if low is not None and high is not None and low != high:
        return f"{sign}{show(low)}–{show(high)}{unit}"
    start = "" if low is not None and high is not None else "from " if high is None else "up to "
    return f"{start}{sign}{show(top)}{unit}"


def _whole(n: float | None) -> float | int | None:
    return int(n) if n is not None and n == int(n) else n


def _midnight(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp())


def _iso(seconds: int | None) -> str | None:
    return None if seconds is None else datetime.fromtimestamp(seconds, UTC).isoformat()


def _doc(jobs: list[sqlite3.Row]) -> LocalDoc:
    """One result from the postings that repeat it: the best-read, newest one speaks for all."""

    def stamp(j: sqlite3.Row) -> int:
        """Its day of posting is known, not the hour: the end of it, or when it was first seen."""
        day, seen = _posted(j)[0], int(j["first_seen"])
        return seen if day is None else min(seen, _midnight(day) + 86_399)

    live = [r for r in jobs if r["active"]]
    everyone, jobs = jobs, live or jobs  # what is gone says nothing about what is left
    j = max(jobs, key=lambda r: (r["quality"] == "good", bool(r["known"]), stamp(r), r["id"]))
    title, level = _title(j["title"], j["read_title"], j["read_level"], j["titled"])
    company, (location, places) = j["company"], _location(j)
    kind = j["said_type"]
    # Without a text there is only what the site says.
    mode = j["work_mode"] if j["known"] else "remote" if j["remote"] else None
    least, most = j["experience_min"], j["experience_max"]
    paid = "salary" if j["said_min"] is None and j["said_max"] is None else "said"
    low, high, currency, period = (j[f"{paid}_{c}"] for c in ("min", "max", "currency", "period"))
    bottom, top = yearly(low, currency, period), yearly(high, currency, period)
    amounts = [n for n in (bottom, top) if n is not None]
    skills = json.loads(j["skills"] or "[]")
    closes = j["closes_on"]
    shown = low is not None or high is not None
    quality = "raw" if j["formatted"] is None else j["quality"] or "raw"
    if is_clickbait(j["title"]):
        quality = "thin"
    newest = max(map(stamp, jobs))
    days = [(day, more) for day, more in map(_posted, jobs) if day is not None]
    posted, older = max(days, default=(None, False))
    first_seen = min(r["first_seen"] for r in jobs)
    card = {
        "id": j["id"], "title": title, "company": company, "location": location, "job_type": kind,
        "salary_text": salary_text(low, high, currency, period), "salary_min": _whole(low),
        "salary_max": _whole(high), "salary_currency": currency, "salary_period": period,
        "posted_at": None if posted is None else _iso(_midnight(posted)),
        "posted_or_older": older, "remote": mode == "remote", "country": "IN", "url": j["url"],
        "first_seen_at": _iso(first_seen), "is_active": bool(live), "site": j["site"],
        "cities": places, "work_mode": mode, "category": j["category"],
        "experience_min": _whole(least), "experience_max": _whole(most), "skills": skills,
        "summary": j["summary"], "fresher": bool(j["fresher"]), "closes_on": closes,
        "industry": j["industry"],
    }  # fmt: skip
    facts = {
        "company": company, "city": places, "category": j["category"], "job_type": kind,
        "work_mode": mode, "exp_min": None if least is None and most is None else int(least or 0),
        "exp_max": None if most is None else -int(-most // 1), "fresher": int(bool(j["fresher"])),
        "pay_top": max(amounts, default=None),
        "pay": sum(amounts) // len(amounts) if amounts else None,
        "level": level, "industry": j["industry"],
        "degree": j["degree"], "branch": json.loads(j["branches"] or "[]"),
        "benefits": json.loads(j["benefits"] or "[]"), "shift": j["shift"],
        "grad_year": [str(y) for y in json.loads(j["grad_years"] or "[]")],
        "travel": _flag(j["travel"]), "relocation": _flag(j["relocation"]),
        "walk_in": _flag(j["walk_in"]), "women": _flag(j["women"]),
        "salary_shown": "true" if shown else None, "cgpa_min": j["cgpa_min"],
        "closes": None if closes is None else date.fromisoformat(closes).toordinal(),
    }  # fmt: skip
    # Found by the board's own name for the employer and by its initials too: TCS.
    words = WORDS.tokens(company)
    initials = "".join(w[0] for w in words) if len(words) > 2 else ""
    return LocalDoc(
        key=j["id"], family=j["family"], title=title, title_key=j["title_key"], stamp=newest,
        first_seen=first_seen, card=card, facts=facts, records=[r["id"] for r in everyone],
        tags=skills, names=f"{company} {j['raw_company']} {initials}",
        context=" ".join([j["location"] or "", location or "", j["category"] or ""]),
        summary=j["summary"] or "",
        active=bool(live), boost=QUALITY[quality], ready=_ready(j, first_seen),
    )  # fmt: skip


def _flag(value: int | None) -> str | None:
    return None if value is None else "true" if value else "false"


def _ready(j: sqlite3.Row, first_seen: int) -> int | None:
    """When trackers may tell of a job: once its text was read, since its category and experience
    come from there. A text read again long after must not make an old job new."""
    if not j["text_hash"]:
        return first_seen
    if j["formatted"] is None:
        return None
    read = j["formatted"] // 1_000_000
    return max(first_seen, read) if read - first_seen < NEW_FOR_S else first_seen
