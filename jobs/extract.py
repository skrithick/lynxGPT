"""What tells a careers site's jobs from the rest of it, and what one job's page says.

`lynxlib.listing` finds the listing with the words in `JOB_RULES`. Everything read here is
untrusted, so nothing may raise on odd input.
"""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import pairwise
from typing import Any
from urllib.parse import urlsplit

from jobs.adapters import detect
from jobs.listing import Record
from lynxlib.agent.checks import shows_title
from lynxlib.core.errors import LynxError
from lynxlib.documents import clean_text, parse_country, slugify, squash
from lynxlib.documents.dom import (
    Element,
    in_chrome,
    in_footer,
    main_html,
    visible_strings,
    visible_text,
)
from lynxlib.documents.embedded import Keys, is_title, leaves, schema_nodes, walk
from lynxlib.documents.parsers import address_text, place_text
from lynxlib.fetch import absolute_url, registrable_domain
from lynxlib.listing.page import Page
from lynxlib.listing.rules import CardFact, KeyField, ListingRules
from lynxlib.listing.shapes import find_column, html_of
from lynxlib.listing.source import Reply

MIN_TEXT_CHARS = 200  # a job page with less than this did not render


class FoundPlatform(LynxError):
    """The site's jobs live on a known platform, so its adapter should read them."""

    code = "found_platform"

    def __init__(self, platform: str, config: dict[str, Any]) -> None:
        super().__init__(f"jobs are on {platform}")
        self.platform = platform
        self.config = config


# --- places ---


def names_place(text: str | None) -> bool:
    return parse_country(text) is not None


def in_india(text: str | None) -> bool:
    return parse_country(text, prefer="IN") == "IN"


def outside_india(location: str | None) -> bool:
    return names_place(location) and not in_india(location)


def may_be_in_india(url: str) -> bool:
    """False for "/job/london/...": a part names a place abroad, and none names one in India."""
    parts = [re.sub(r"[-_+]|%20", " ", s) for s in urlsplit(url).path.split("/")]
    return any(in_india(p) for p in parts) or not any(outside_india(p) for p in parts)


# --- schema.org ---


def job_postings(doc: Element, base: str) -> list[Record]:
    """Every schema.org JobPosting on a page. One without a `url` is the page's own job."""
    return [r for node in schema_nodes(doc, "JobPosting") if (r := read_posting(node, base))]


def read_posting(node: dict[str, Any], base: str) -> Record:
    """The job in one schema.org JobPosting, or {} when it has no title."""
    title = clean_text(node.get("title")) or clean_text(node.get("name"))
    if not title:
        return {}
    record: Record = {"title": title}
    link = node.get("url")
    if isinstance(link, str) and (url := absolute_url(base, link)):
        record["url"] = url
    number = node.get("identifier")
    number = number.get("value") if isinstance(number, dict) else number
    if text := clean_text(number):
        record["ats_id"] = text
    places = node.get("jobLocation")
    spots = [
        place_text(p.get("address") or p.get("name")) if isinstance(p, dict) else place_text(p)
        for p in (places if isinstance(places, list) else [places])
    ]
    where = [s for s in spots if s]
    if node.get("jobLocationType") == "TELECOMMUTE":
        home = place_text(node.get("applicantLocationRequirements"))
        where = where or [f"Remote, {home}" if home else "Remote"]
    if where:
        record["location"] = "; ".join(dict.fromkeys(where))
    if text := clean_text(node.get("datePosted")):
        record["posted_date"] = text
    kind = node.get("employmentType")
    kinds = [str(k).replace("_", " ") for k in (kind if isinstance(kind, list) else [kind])]
    if kinds := [k.lower() for k in kinds if _JOB_TYPE.search(k)]:
        record["job_type"] = ", ".join(kinds)
    if text := _pay(node.get("baseSalary")):
        record["salary_text"] = text
    names = ("description", "responsibilities", "qualifications", "experienceRequirements")
    body, _ = html_of(((n, node.get(n)) for n in names), _MAIN_TEXT_KEY)
    if body:
        record["description"] = body
    return record


def _pay(base: Any) -> str | None:
    if not isinstance(base, dict):
        return clean_text(base) if isinstance(base, str) else None
    value = base.get("value")
    inner = value if isinstance(value, dict) else {"value": value}
    low = clean_text(inner.get("minValue")) or clean_text(inner.get("value"))
    high = clean_text(inner.get("maxValue"))
    if not low or low == "0":
        return None
    unit = clean_text(inner.get("unitText")) or ""
    amount = f"{low} - {high}" if high and high != low else low
    return squash(f"{clean_text(base.get('currency')) or ''} {amount} {unit.lower()}")


# --- words ---

_JOB = (
    r"jobs?|positions?|openings?|vacanc(?:y|ies)|requisitions?|roles?|postings?|opportunit(?:y|ies)"
)
# Names a key may have, best first, compared in lower case without punctuation.
_SURE_TITLES = (
    "jobtitle", "postingtitle", "positiontitle", "requisitiontitle", "vacancytitle",
    "openingtitle", "jobname", "positionname", "jobopeningname", "designation",
)  # fmt: skip
_TITLES = (*_SURE_TITLES, "title", "displayname", "position", "role", "rolename", "name")
_URLS = (
    "joburl", "url", "absoluteurl", "canonicalurl", "canonicalpositionurl", "detailurl",
    "detailsurl", "jobdetailurl", "joblink", "permalink", "link", "href", "jobpath", "path",
    "externalurl", "hostedurl", "publicurl", "applyurl", "applylink", "applicationurl",
)  # fmt: skip
_IDS = (
    "jobid", "id", "requisitionid", "reqid", "jobreqid", "jobcode", "referencecode",
    "requisitionnumber", "refnumber", "reference", "externalid", "positionid", "uuid", "guid",
)  # fmt: skip
_POSTED_KEYS = (
    "posteddate", "dateposted", "postedon", "postedat", "postingdate", "jobposteddate",
    "publisheddate", "publishedat", "publishdate", "publishedon", "firstpublished", "displaydate",
    "createdat", "createddate", "createdon", "datecreated", "opendate",
)  # fmt: skip
_PLACES = (
    "locations", "location", "joblocations", "joblocation", "fulllocation", "locationname",
    "locationstext", "primarylocation", "worklocation", "locationcity", "offices", "office",
    "cities", "city",
)  # fmt: skip
_TOTALS = (
    "totaljobs", "totalcount", "totalresults", "totalhits", "totalrecords", "totalitems",
    "totalelements", "total", "numfound", "nbhits", "found", "jobscount", "jobcount",
    "recordcount", "resultcount", "count",
)  # fmt: skip
_FIELDS = {
    "location": KeyField(_PLACES, "place"),
    "posted_date": KeyField(_POSTED_KEYS),
    "job_type": KeyField((
        "employmenttype", "jobtype", "scheduletype", "jobscheduletype", "worktype",
        "contracttype", "positiontype", "timetype", "workertype", "typeofemployment",
    ), "texts"),
    "experience_level": KeyField((
        "experience", "experiencelevel", "yearsofexperience", "experiencerange",
        "workexperience", "requiredexperience", "joblevel",
    ), "text"),
    "min_years": KeyField(
        ("minexperience", "minexp", "minexperiencelevel", "experiencemin", "minyears")
    ),
    "max_years": KeyField(
        ("maxexperience", "maxexp", "maxexperiencelevel", "experiencemax", "maxyears")
    ),
    "salary_text": KeyField(
        ("salary", "salaryrange", "salarytext", "compensation", "ctc", "payrange"), "text"
    ),
    "skills": KeyField(
        ("skills", "keyskills", "requiredskills", "primaryskills", "mandatoryskills"), "names"
    ),
}  # fmt: skip
_MAIN_TEXT_KEY = re.compile(r"description|responsibilit|content|overview|whatyou", re.I)


def _one_of(names: tuple[str, ...]) -> re.Pattern[str]:
    return re.compile(rf"^(?:{'|'.join(names)})$")


_JOB_TYPE = re.compile(
    r"(?:full|part)[\s-]?time|permanent|contract(?:or)?|intern(?:ship)?|temporary|fixed[\s-]term"
    r"|apprentice(?:ship)?",
    re.I,
)

JOB_RULES = ListingRules(
    nouns=_JOB,
    record_word=re.compile(rf"(?<![a-z])(?:{_JOB}|job-?(?:details?|description)s?)(?![a-z])", re.I),
    section_word=re.compile(r"career|hiring|recruit|join|work-?(?:with|at|for)|vacan|job", re.I),
    record_key=re.compile(r"job|position|opening|vacanc|requisition|posting", re.I),
    other_path=re.compile(
        r"blog|news|stor(?:y|ies)|event|press|article|insight|categor|department|teams?(?:/|$)"
        r"|location|/search|filter|saved|alert|login|legal|privacy|benefit",
        re.I,
    ),
    listing_link=re.compile(
        r"\b(?:search|view|see|browse|explore|find|show|all|open|current|latest|job)\b"
        rf"(?:\s+[\w']+){{0,3}}?\s+(?:{_JOB}|jobs?)\b|^\W*(?:{_JOB}|job search|careers?)\W*$"
        r"|^(?:we.?re|we are) hiring|\bjoin (?:us|our team)\b|\bapply now\b",
        re.I,
    ),
    listing_path=re.compile(
        r"(?:^|/)(?:jobs?|search-?jobs|jobs?-?search|job-?(?:list(?:ings?)?|openings?)"
        r"|openings?|(?:open|current)-(?:positions|roles|jobs|openings)|positions"
        r"|vacanc(?:y|ies)|opportunities|all-jobs|explore-jobs|careers?/search)(?:\.\w+)?/?$",
        re.I,
    ),
    list_title=re.compile(
        rf"^\W*\d+\+?\s+(?:open\s+)?(?:{_JOB})\b|^all\s+(?:open\s+)?(?:{_JOB})\b"
        rf"|^(?:all|view|see|search|browse|explore|find)\b.*\b(?:{_JOB})\W*$"
        r"|^(?:jobs?|careers?|life|working)\s+(?:in|at|for|by)\b",
        re.I,
    ),
    id_field="ats_id",
    id_keys=_IDS,
    title_keys=_TITLES,
    url_keys=_URLS,
    fields=_FIELDS,
    sure_title_keys=_SURE_TITLES,
    evidence_fields=(
        frozenset({"location"}),
        frozenset({"job_type"}),
        frozenset({"experience_level", "min_years"}),
    ),
    evidence_keys=(
        _one_of((*_IDS[2:10], "jobid", "jobreference")),
        _one_of(_POSTED_KEYS[:6]),
        _one_of(("applyurl", "applylink", "applicationurl")),
        re.compile("jobdesc|responsibilit|qualification"),
        re.compile("^job"),
    ),
    side_array=re.compile(
        r"internal|referral|expired|closed|similar|related|recommend|recent|featured|saved",
        re.I,
    ),
    text_key=re.compile(
        r"description|responsibilit|qualification|requirement|overview|content|aboutthe"
        r"|whatyou|jobsummary|whoyou",
        re.I,
    ),
    main_text_key=_MAIN_TEXT_KEY,
    total_keys=_TOTALS,
    id_param=re.compile(r"job|req|posit|vacan|opening|^id$|^jid$|^pid$", re.I),
    generic_title=re.compile(
        r"(?:apply(?: now| here| online)?|(?:view|see|read|learn|know|show|explore)(?: the)?"
        r"(?: full)?(?: more| jobs?| details?| roles?| positions?| openings?| description)*"
        r"|(?:job )?details?|more(?: info(?:rmation)?)?|share|save(?: job)?|open|link"
        r"|click here|home|careers?|jobs?|next|previous|back|new)[\s›»>→.]*",
        re.I,
    ),
    title_class=re.compile("title|position|role", re.I),
    card_facts=(
        CardFact("job_type", _JOB_TYPE, 39),
        CardFact(
            "posted_date",
            re.compile(
                r"\A(?:(?:posted|published)\b.{0,30}(?:\d|today|yesterday).{0,20}"
                r"|.{0,20}\b(?:days?|weeks?|months?|hours?) ago)\Z",
                re.I,
            ),
        ),
    ),
    time_field="posted_date",
    place_label=re.compile(r"^(?:job\s+)?(?:locations?|city|office|place)\b\s*[:\-–]?\s*", re.I),
    schema_type="JobPosting",
    schema_record=read_posting,
)


def settle_years(record: Record) -> None:
    """Turns the lowest and highest years a board gives into words."""
    low, high = record.pop("min_years", None), record.pop("max_years", None)
    if low and "experience_level" not in record:
        record["experience_level"] = f"{low}-{high} years" if high else f"{low}+ years"


# --- a known platform behind the page ---


def _detect(url: str) -> tuple[str, dict[str, Any]] | None:
    with contextlib.suppress(ValueError):
        return detect(url)
    return None


def find_platform(page: Page, requests: Iterable[Reply | str] = ()) -> FoundPlatform | None:
    """The platform that serves this site's jobs, or None.

    What the page embeds or asks for settles it alone. Links need more: several to one board, or
    one that is named like the site or says it leads to jobs. A page that links to many boards (an
    investor's portfolio) belongs to none of them.
    """
    if hit := _detect(page.url):
        return FoundPlatform(*hit)
    own = [r for r in requests if isinstance(r, str)] + [
        r.url for r in requests if isinstance(r, Reply)
    ]
    for tag in ("iframe", "script", "embed"):
        own += [u for el in page.doc.iter(tag) if (u := absolute_url(page.url, el.get("src")))]
    for url in own:
        if hit := _detect(url):
            return FoundPlatform(*hit)

    label = slugify(registrable_domain(page.url).partition(".")[0]).replace("-", "")
    links: dict[str, set[str]] = {}
    boards: dict[str, tuple[str, dict[str, Any]]] = {}
    vouched: set[str] = set()

    def add(url: str, text: str, aside: bool) -> None:
        hit = _detect(url)
        if hit is None:
            return
        key = json.dumps(hit, sort_keys=True, default=str)
        boards[key] = hit
        links.setdefault(key, set()).add(url)
        named = len(label) > 2 and label in re.sub(r"[^a-z0-9]", "", key.lower())
        if named or (not aside and JOB_RULES.listing_link.search(text)):
            vouched.add(key)

    for a, url in page.links:
        add(url, squash(a.text_content())[:200], in_chrome(a) and in_footer(a))
    data = [*page.blobs, *(r.data for r in requests if isinstance(r, Reply))]
    for url in _web_addresses(data):
        add(url, "", True)
    if not links:
        return None
    key = max(links, key=lambda k: (k in vouched, len(links[k])))
    every = sum(len(urls) for urls in links.values())
    if key in vouched or (len(links[key]) >= 2 and len(links[key]) >= 0.6 * every):
        return FoundPlatform(*boards[key])
    return None


def _web_addresses(blobs: Iterable[Any]) -> set[str]:
    out: set[str] = set()
    for blob in blobs:
        for _, value in walk(blob):
            if isinstance(value, str) and value.startswith("http") and len(value) < 500:
                out.add(value)
                if len(out) >= 3_000:
                    return out
    return out


# --- one job's page ---

_GONE = re.compile(
    r"no longer (?:available|accepting|open|active)|(?:job|position|posting|vacancy|role)\b.{0,20}"
    r"\b(?:has been|is|has) (?:filled|closed|expired|removed)",
    re.I,
)
_TEXT_AREA = re.compile(
    r"job-?_?(?:description|detail|content|body)|posting-?_?(?:desc|body)", re.I
)
_LABELLED_PLACE = re.compile(r"^(?:job\s+)?(?:work\s+)?locations?\s*[:\-–]\s*(\S.{1,150})", re.I)


def _data_job(blobs: Iterable[Any], title: str) -> Record:
    """The job's text and place in a page's data, for pages that a script fills in."""
    best: Record = {}
    text_key = JOB_RULES.text_key
    for blob in blobs:
        for _, node in walk(blob):
            if not isinstance(node, dict):
                continue
            row: dict[Keys, Any] = {(str(k),): v for k, v in node.items()}
            named = find_column([row], JOB_RULES.title_keys, is_title)
            if named is None or squash(str(row[named])).casefold() != title.casefold():
                continue
            texts = ((p[-1], v) for p, v in leaves(node).items() if text_key.search(p[-1]))
            text, full = html_of(texts, _MAIN_TEXT_KEY)
            if text and full and len(text) > len(best.get("description", "")):
                best = {"description": text}
                at = find_column([row], _PLACES, lambda v: place_text(v) is not None)
                if where := place_text(row[at]) if at else address_text(node):
                    best["location"] = where
    return best


@dataclass
class JobPage:
    record: Record  # what the page adds; no `description` when its text could not be read
    in_india: bool  # the page names India or a place in it
    gone: bool = False  # it says the job is closed


def read_job(page: Page, title: str | None, replies: Iterable[Reply] = ()) -> JobPage:
    """One job's page. `title` is the one its listing gave, to know the page is really its own."""
    name = squash(page.doc.findtext(".//title") or "")
    strings = list(visible_strings(page.doc))
    lines = [text for text, _ in strings]
    whole = " ".join(lines)
    posts = job_postings(page.doc, page.url)
    if title:
        posts = [p for p in posts if shows_title(title, p["title"])]
    record: Record = dict(posts[0]) if posts else {}
    record.pop("url", None)
    if "title" not in record:
        heads = [squash(visible_text(h)) for h in page.doc.iter("h1")]
        head = next((h for h in heads if is_title(h) and not JOB_RULES.list_title.search(h)), None)
        if head:
            record["title"] = head
    if "location" not in record:
        labelled = [m[1] for line in lines if (m := _LABELLED_PLACE.match(line))]
        after = [b for a, b in pairwise(lines) if not JOB_RULES.place_label.sub("", a)]
        near = next((p for p in labelled + after if parse_country(p) and len(p) < 150), None)
        if near:
            record["location"] = near
    # A country picker or a list of offices in the footer says nothing about the job.
    indian = in_india(record.get("location")) or any(
        len(line) < 200 and in_india(line) and not in_chrome(el) for line, el in strings
    )
    gone = any(len(line) < 200 and _GONE.search(line) for line in lines)
    if len(clean_text(record.get("description")) or "") < MIN_TEXT_CHARS:
        record.pop("description", None)
        wanted = title or record.get("title") or ""
        data = _data_job([*page.blobs, *(r.data for r in replies)], wanted)
        record = data | record
        indian = indian or in_india(data.get("location"))
        own = not data and wanted and shows_title(wanted, f"{name} {whole}")
        if own and (text := main_html(page.doc, text_area=_TEXT_AREA)):
            record["description"] = text
    return JobPage(record, indian, gone)
