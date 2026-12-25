from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from lynxlib.crawl import (
    CrawlRules,
    CrawlSettings,
    SitemapEntry,
    classify,
    drop_reason,
    fill_prompt,
    normalize,
    parse_label,
    read_sitemap,
    write_sitemap,
)
from lynxlib.deps import Settings

SITE = "https://www.example.test/home"

# One institution's patterns, as a real app would give them.
RULES = CrawlRules(
    start_urls=(f"{SITE}/",),
    allowed_domains=("www.example.test",),
    https_only=True,
    dead_paths=(
        "/home/about/visions/",
        "/home/about/history/",
        "/home/students/welfare/",
        "/home/research/",
    ),
    blocked_paths=(
        r"/other/tenders",
        r"/administration/sp(/|$)",
        r"/Stores[-_]GeM[-_]",
        r"/NIT_T[-_]Tender",
        r"[-_]Tender[-_]\d{4}",
        r"/GeM[-_]Bid",
        r"/Quotation[-_]\d",
        r"/other/jobs",
        r"/righttoinfoact/",
        r"/home/webteam(/|$)",
        r"/departments/[^/]+/webteam(/|$)",
        r"/departments/[^/]+/home(/|$)",
        r"/\+[a-z]",
        r"/@@?[a-z]",
        r"/departments/faculty/",
        r"/faculty/[^/]+/.+",
        r"/students/events/",
        r"/fees_section/previous",
        r"/fee_details/",
        r"/hostelsnmess/.*\.pdf$",
        r"/students/clubsnassocs/",
        r"/students/circulars/",
        r"/academics/scholarships/",
        r"/home/id/",
        r"/iday",
        r"/rc/q1journals",
        r"/icsr/teqip3",
        r"/nirf/.*(?<!\d)20(1\d|2[0-4])(?!\d)",
        r"/login",
        r"/logout",
        r"/signup",
        r"/register",
        r"/gallery(/|$)",
        r"/photos?(/|$)",
        r"/videos?(/|$)",
        r"/sitemap",
        r"/search(/|$|\?)",
        r"/tag/",
        r"/social[-_]?media",
        r"/webmail",
        r"/erp(/|$)",
    ),
    pdf_allow=(
        r"curriculum|syllabus|regulation|rules|ordinance|fee|calendar|time[-_ ]?table|brochure",
        r"prospectus|admission|policy|nirf|annual[-_]report|circular|notice|scholarship|holiday",
    ),
    pdf_min_year=2020,
    pdf_year_exempt=(r"/curriculum/",),
    blocked_link_text=(
        r"\btender(s)?\b",
        r"\bquotation(s)?\b",
        r"\bpurchase\s+order\b",
        r"\bgem\s+bid\b",
        r"\bprocurement\b",
        r"\bstores\s+&\s+purchase\b",
        r"\bback\s+to\s+top\b",
        r"\bskip\s+to\s+(main|content|navigation)\b",
        r"\bprint\s+(this\s+)?page\b",
        r"\bshare\s+(on|via)\b",
        r"\bfacebook\b|\btwitter\b|\binstagram\b|\blinkedin\b|\byoutube\b",
        r"\bjrf\s+advertisement\b",
        r"\bproject\s+staff\b",
        r"\brecruitment\s+notification\b",
    ),
    pdf_skip_names=(
        r"tender",
        r"gem[-_]bid",
        r"gem[-_]po",
        r"purchase[-_]order",
        r"quotation",
        r"procurement",
        r"corrigendum",
        r"stores[-_]",
        r"nit_t[-_]tender",
        r"rate[-_]contract",
        r"equipment[-_]purchase",
        r"chemicals?[-_]",
        r"consumables?[-_]",
        r"jrf",
        r"srf",
        r"\bra[-_]",
        r"project[-_]staff",
        r"apprentice",
        r"logo",
        r"diamond[-_]jubilee",
        r"certificate[-_]template",
        r"form[-_]\d+",
    ),
    pdf_keep_names=(
        r"syllabus",
        r"curriculum",
        r"ordinance",
        r"regulation",
        r"rules[-_ ]and[-_ ]reg",
        r"admission[-_]notice",
        r"fee[-_]structure",
        r"fee[-_]notification",
        r"academic[-_]calendar",
        r"exam[-_]schedule",
        r"time[-_]?table",
        r"circular",
        r"notice[-_]",
        r"brochure",
        r"prospectus",
        r"placement[-_]report",
        r"nirf",
        r"annual[-_]report",
        r"conduct[-_ ]and[-_ ]discipl",
        r"disciplinary[-_ ]code",
        r"hostel[-_ ]resid",
        r"students[-_ ]conduct",
        r"\bair[-_]\d{4}",
        r"\borcr[-_]",
    ),
    classify_prompt="URL: {url}\nTitle: {title}\n{content_preview}\nHIGH, LOW or SKIP?",
)

BODY = (
    "The B.Tech curriculum covers engineering fundamentals across all branches and semesters, "
    "including electives."
)


def page(body: str, title: str = "Programmes") -> str:
    return f"<html><head><title>{title}</title></head><body>{body}</body></html>"


def judge(url: str, body: str = BODY, status: int = 200, content_type: str = "text/html"):
    return classify(RULES, url=url, status=status, content_type=content_type, body_text=page(body))


@pytest.mark.parametrize(
    "path",
    [
        "/login/",
        "/gallery/",
        "/search/",
        "/webmail/",
        "/logo.png",
        "/style.css",
        "/script.js",
        "/archive.zip",
        "/video.mp4",
        "/font.woff2",
        "/data.xml",
        "/report.docx",
        "/other/tenders/",
        "/other/tenders/CHE_CHEMICALS_SEP_2026.pdf",
        "/other/tenders/Stores-GeM-PO-2025-26.pdf",
        "/other/tenders/NIT_T-Tender-EE-2024.pdf",
        "/administration/sp/",
        "/administration/sp/annual_procurement.html",
        "/other/jobs/",
        "/other/jobs/index.html",
        "/other/jobs/previous/",
        "/other/jobs/pop/index.html",
        "/contact/+search",
        "/about/+login",
        "/students/clubsnassocs/+view",
        "/+edit",
        "/@@search",
        "/@navigation",
        "/webteam/",
        "/webteam/index.html",
        "/academics/departments/cse/webteam/",
        "/academics/departments/ece/webteam/index.html",
        "/academics/departments/mech/home/",
        "/righttoinfoact/",
        "/righttoinfoact/officers/",
        "/Stores-GeM-2026/batch1.pdf",
        "/GeM-Bid-2024-Notice.pdf",
        "/about/visions/",
        "/about/history",
        "/Students/Welfare/",
        "/research/",
        "/academics/departments/faculty/jana.pdf",
        "/academics/departments/physics/Faculty/ashok/publications/",
        "/students/events/press/Haripriya.pdf",
        "/academics/fees_section/previous/old.html",
        "/students/facilitiesnservices/hostelsnmess/HOSTEL_FEES.pdf",
        "/academics/nirf/2.%20NIRF%202022%20Engineering.pdf",
        "/ICNGM2026.pdf",
        "/academics/scholarships/CSS-2014.pdf",
        "/scholarship-alumini-2012.pdf",
    ],
)
def test_noise_is_dropped(path: str) -> None:
    assert drop_reason(RULES, SITE + path)


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/academics/",
        "/notices/notice.html",
        "/departments/cse/",
        "/contact.php",
        "/admissions/btech/",
        "/rc/",
        "/iqac/",
        "/nirf/",
        "/students/facilitiesnservices/",
        "/docs/fee_structure.pdf",
        "/administration/annualreports/Annual_Report_2024-25.pdf",
        "/academics/departments/physics/Faculty/ashok/",
        "/academics/curriculum/B.Tech-ME-2016-v3.pdf",
        "/academics/nirf/nirf2025/NIRF%202025.pdf",
        "/Holidays-2026.pdf",
    ],
)
def test_content_is_fetched(path: str) -> None:
    assert drop_reason(RULES, SITE + path) is None


@pytest.mark.parametrize(
    "text",
    [
        "Back to Top",
        "BACK TO TOP",
        "Skip to Main Content",
        "Share on Facebook",
        "Print This Page",
        "Follow us on Twitter",
        "Tenders",
        "View Tenders",
        "Quotation Notice",
        "Purchase Order",
        "GeM Bid",
        "Procurement Details",
        "Stores & Purchase",
        "JRF Advertisement",
        "Project Staff Recruitment",
    ],
)
def test_link_text_drops_the_link(text: str) -> None:
    assert drop_reason(RULES, f"{SITE}/page.html", text) == "blocked link text"


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        (f"{SITE}/research", "dead path"),
        (f"{SITE}/a.png", "extension not allowed"),
        (f"{SITE}/other/jobs/", "blocked path"),
        (f"{SITE}/x.pdf", "PDF not on the allowlist"),
        (f"{SITE}/fee-2019.pdf", "PDF too old"),
        ("https://elsewhere.test/home/", "domain not allowed"),
        ("https://notwww.example.test.evil.test/", "domain not allowed"),
        ("ftp://www.example.test/file", "not a web address"),
        ("/home/academics/", "not a web address"),
        ("http://[bad", "unreadable URL"),
        ("http://www.example.test:port/", "unreadable URL"),
    ],
)
def test_the_reason_names_the_rule(url: str, reason: str) -> None:
    assert drop_reason(RULES, url) == reason


def test_the_home_page_is_dead_only_if_named() -> None:
    rules = CrawlRules(start_urls=(SITE,), allowed_domains=("example.test",), dead_paths=("/",))
    assert drop_reason(rules, "https://example.test/") == "dead path"
    assert drop_reason(rules, "https://example.test/a") is None


def test_subdomains_are_allowed_whatever_the_case() -> None:
    rules = CrawlRules(start_urls=("https://example.test/",), allowed_domains=("Example.TEST",))
    assert drop_reason(rules, "https://WWW.Example.test/a") is None
    assert drop_reason(rules, "https://example.test/a") is None
    assert drop_reason(rules, "https://badexample.test/a") == "domain not allowed"


def test_the_year_limit_reads_every_year_in_the_name() -> None:
    assert drop_reason(RULES, f"{SITE}/fee-report-2019-2021.pdf") == "PDF too old"
    assert drop_reason(RULES, f"{SITE}/fee-report-2021.pdf") is None
    bare = CrawlRules(start_urls=(SITE,), allowed_domains=("example.test",), pdf_min_year=2020)
    assert drop_reason(bare, f"{SITE}/report-2019-2021.pdf") == "PDF too old"
    assert drop_reason(bare, f"{SITE}/report-2021.pdf") is None


def test_a_link_can_say_what_its_pdf_is() -> None:
    rules = RULES.model_copy(update={"pdf_allow_link_text": (r"\bsyllabus\b",)})
    url = f"{SITE}/files/doc_123.pdf"
    assert drop_reason(rules, url, "CSE Syllabus") is None
    assert drop_reason(rules, url, "Click here") == "PDF not on the allowlist"
    assert drop_reason(RULES, url, "CSE Syllabus") == "PDF not on the allowlist"
    # The other rules still count.
    assert drop_reason(rules, f"{SITE}/login/doc.pdf", "Syllabus") == "blocked path"
    assert drop_reason(rules, f"{SITE}/files/doc_2012.pdf", "Syllabus") == "PDF too old"
    assert drop_reason(rules, url, "Syllabus tender") == "blocked link text"


def test_the_query_is_matched_as_written() -> None:
    assert drop_reason(RULES, f"{SITE}/x.aspx?next=%2Flogin") is None
    assert drop_reason(RULES, f"{SITE}/x.aspx?next=/LOGIN") == "blocked path"


def test_http_is_rewritten_only_when_asked() -> None:
    assert normalize(RULES, "HTTP://www.example.test/a?u=http://b") == (
        "https://www.example.test/a?u=http://b"
    )
    assert normalize(RULES, "https://www.example.test/a") == "https://www.example.test/a"
    plain = CrawlRules(start_urls=(SITE,), allowed_domains=("example.test",))
    assert normalize(plain, "http://example.test/a") == "http://example.test/a"


def test_rules_survive_json() -> None:
    again = CrawlRules.model_validate_json(RULES.model_dump_json())
    assert again == RULES
    assert drop_reason(again, f"{SITE}/other/jobs/") == "blocked path"


@pytest.mark.parametrize(
    "bad",
    [
        {"blocked_paths": ("(",)},
        {"pdf_keep_names": ("[a-",)},
        {"blocked_link_text": ("a{99999999999}",)},
        {"blocked_paths": "/login"},
        {"allowed_domains": "example.test"},
        {"allowed_domains": ()},
        {"start_urls": ()},
        {"blocked_path": ("/login",)},
        {"start_urls": (" ",)},
        {"dead_paths": ("",)},
        {"allowed_domains": ("example.test", "")},
        {"blocked_paths": ("",)},
        {"pdf_allow": (" ",)},
        {"pdf_allow_link_text": ("(",)},
        {"pdf_allow_link_text": ("",)},
        {"pdf_year_exempt": ("",)},
        {"blocked_link_text": ("",)},
        {"dead_page_text": ("",)},
        {"pdf_skip_names": ("",)},
        {"pdf_keep_names": ("",)},
        {"allowed_extensions": ("", "pdf")},
        {"classify_prompt": "{url} {body}"},
        {"classify_prompt": "{url.host}"},
        {"classify_prompt": "{}"},
        {"classify_prompt": "{title!r:>10}"},
        {"classify_prompt": "{url"},
    ],
)
def test_bad_rules_are_refused(bad: dict[str, object]) -> None:
    values: dict[str, object] = {"start_urls": (SITE,), "allowed_domains": ("example.test",)}
    with pytest.raises(ValidationError):
        CrawlRules(**(values | bad))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("raw", "label"),
    [
        ("HIGH", "high"),
        ("HIGH\n", "high"),
        ("The answer is HIGH.", "high"),
        ("SKIP", "skip"),
        ("  SKIP  ", "skip"),
        ("skip this page", "skip"),
        ("LOW", "low"),
        ("Unknown output xyz", "low"),
        ("", "low"),
        ("HIGHSCORE", "high"),
    ],
)
def test_parse_label(raw: str, label: str) -> None:
    assert parse_label(raw) == label


@pytest.mark.parametrize(
    ("name", "label"),
    [
        *[
            (name, "skip")
            for name in (
                "CHE_CHEMICALS_SEP_2026.pdf",
                "Stores-GeM-PO-2025-26.pdf",
                "GeM-Bid-2024-Notice.pdf",
                "JRF_Advertisement_CSE_2024.pdf",
                "SRF_Recruitment_ECE.pdf",
                "RA_Position_Physics.pdf",
                "Project_Staff_ME_2025.pdf",
                "Apprentice_Training_2024.pdf",
                "Stores_Annual_Procurement_2024.pdf",
                "NIT_T-Tender-EE-2024.pdf",
                "Corrigendum_Tender_1.pdf",
                "Lab_Consumables_Purchase.pdf",
                "NIT-diamond-jubilee-logo.pdf",
                "logo_NITT_2024.pdf",
            )
        ],
        *[
            (name, "high")
            for name in (
                "Syllabus_BTech_CSE_2024.pdf",
                "Curriculum_2023-24.pdf",
                "Ordinance_MTech.pdf",
                "Regulation_PhD_2022.pdf",
                "Admission-Notice-2025.pdf",
                "Fee-Structure-2024-25.pdf",
                "Academic-Calendar-2025.pdf",
                "Exam-Schedule-Sem7.pdf",
                "Timetable_EEE_2024.pdf",
                "Circular_Library_Access.pdf",
                "Notice_Hostel_Rules.pdf",
                "Brochure_Admissions_2025.pdf",
                "Prospectus_2025-26.pdf",
                "Placement-Report-2023-24.pdf",
                "NIRF_Data_2025.pdf",
                "Annual-Report-2024-25.pdf",
                "Rules%20and%20Regulations.pdf",
            )
        ],
        ("lecture_notes.pdf", None),
        ("faculty_achievements.pdf", None),
        ("department_overview.pdf", None),
    ],
)
def test_a_pdf_is_labelled_by_its_name(name: str, label: str | None) -> None:
    assert judge(f"{SITE}/{name}?v=1", content_type="application/pdf")[0] == label


def test_an_undecided_pdf_is_titled_after_its_file() -> None:
    assert judge(f"{SITE}/lecture_notes.PDF", content_type="") == (None, "lecture notes")


@pytest.mark.parametrize(
    "signal",
    [
        "The requested page does not exist.",
        "The requested URL was not found on this server.",
        "404 Not Found",
        "Page Not Found",
        "No page found",
        "Oops! This page does not seem to exist",
    ],
)
def test_a_soft_404_is_skipped(signal: str) -> None:
    assert judge(f"{SITE}/x/", f"{BODY} {signal}") == ("skip", "Programmes")


def test_errors_and_near_empty_pages_are_skipped() -> None:
    assert judge(f"{SITE}/x/", status=404) == ("skip", "")
    assert judge(f"{SITE}/x/", "   ") == ("skip", "Programmes")


def test_an_ordinary_page_is_left_undecided() -> None:
    assert judge(f"{SITE}/x/") == (None, "Programmes")


@pytest.mark.parametrize("body", ["", "\0\0", "\ud800" * 100, "<![bad", "<a href='http://[bad'>"])
def test_odd_input_does_not_raise(body: str) -> None:
    label, title = classify(
        RULES, url=f"{SITE}/x/", status=200, content_type="text/html", body_text=body
    )
    assert label in ("skip", "low", None)
    title.encode()
    assert classify(RULES, url="http://[bad", status=200, content_type="", body_text=body) == (
        "skip",
        "",
    )


def test_the_prompt_holds_the_page_even_with_braces_in_it() -> None:
    body = page(f"{BODY} {{url}} }} {{", "Set {a}")
    prompt = fill_prompt(RULES, url=f"{SITE}/x/", content_type="text/html", body_text=body)
    assert prompt is not None
    assert f"URL: {SITE}/x/\nTitle: Set {{a}}\n" in prompt
    assert "{url} } {" in prompt


def test_the_prompt_preview_is_cut_short() -> None:
    body = page("x" * 5000, "T")
    prompt = fill_prompt(RULES, url=f"{SITE}/x/", content_type="text/html", body_text=body)
    assert prompt is not None
    assert prompt.count("x") < 1520


def test_a_pdf_prompt_names_the_file() -> None:
    prompt = fill_prompt(
        RULES, url=f"{SITE}/lecture_notes.pdf", content_type="application/pdf", body_text=""
    )
    assert prompt is not None
    assert "[PDF document" in prompt
    assert "lecture_notes.pdf" in prompt


def test_without_a_template_there_is_no_prompt() -> None:
    plain = CrawlRules(start_urls=(SITE,), allowed_domains=("example.test",))
    assert fill_prompt(plain, url=SITE, content_type="text/html", body_text="x") is None


def entry(url: str = f"{SITE}/", **fields: object) -> SitemapEntry:
    base: SitemapEntry = {
        "url": url,
        "title": "Home",
        "content_type": "html",
        "discovered_from": None,
        "relevance": "high",
        "status_code": 200,
    }
    return base | fields  # type: ignore[return-value, operator]


def test_a_sitemap_is_written_and_read_back(tmp_path: Path) -> None:
    path = tmp_path / "new" / "sitemap.json"
    assert read_sitemap(path) == []
    entries = [entry(), entry(f"{SITE}/é", relevance="low", title="Études")]
    write_sitemap(path, entries)
    assert read_sitemap(path) == entries
    assert "Études" in path.read_text(encoding="utf-8")
    assert os.listdir(path.parent) == ["sitemap.json"]


def test_the_write_goes_through_a_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "sitemap.json"
    calls: list[tuple[Path, Path]] = []
    replace = os.replace

    def spy(src: Path, dst: Path) -> None:
        calls.append((Path(src), Path(dst)))
        replace(src, dst)

    monkeypatch.setattr(os, "replace", spy)
    write_sitemap(path, [entry()])
    assert calls == [(tmp_path / "sitemap.json.tmp", path)]


def test_a_failed_write_keeps_the_old_file(tmp_path: Path) -> None:
    path = tmp_path / "sitemap.json"
    write_sitemap(path, [entry()])
    with pytest.raises(TypeError):
        write_sitemap(path, [entry(title=object())])
    assert read_sitemap(path) == [entry()]
    assert os.listdir(tmp_path) == ["sitemap.json"]


@pytest.mark.parametrize("content", [b"{not json", b'{"url": "x"}', b"\xff\xfe", b""])
def test_an_unreadable_sitemap_is_moved_aside(
    tmp_path: Path, content: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "sitemap.json"
    path.write_bytes(content)
    with caplog.at_level(logging.WARNING, logger="lynx"):
        assert read_sitemap(path) == []
    assert (tmp_path / "sitemap.json.corrupt").read_bytes() == content
    assert not path.exists()
    assert "sitemap.json.corrupt" in str(caplog.records[0].__dict__["lynx"])


def test_an_io_error_is_not_an_empty_sitemap(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        read_sitemap(tmp_path)  # a folder cannot be read as a file
    assert tmp_path.exists()


def test_unusable_entries_are_skipped_with_one_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "sitemap.json"
    bare = {"url": "https://www.example.test/bare"}
    path.write_text(json.dumps([entry(), "text", {"title": "x"}, {"url": ""}, bare]))
    with caplog.at_level(logging.WARNING, logger="lynx"):
        read = read_sitemap(path)
    assert read == [entry(), entry(bare["url"], title="", relevance="low")]
    assert len(caplog.records) == 1
    assert path.exists()
    copy = tmp_path / "sitemap.json.corrupt"
    assert copy.read_bytes() == path.read_bytes()
    assert "sitemap.json.corrupt" in str(caplog.records[0].__dict__["lynx"])
    read_sitemap(path)  # the same damage again needs no second copy
    assert sorted(os.listdir(tmp_path)) == ["sitemap.json", "sitemap.json.corrupt"]


def test_an_earlier_set_aside_file_is_never_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "sitemap.json"
    for content in (b"one", b"two", b"two", b"three"):
        path.write_bytes(content)
        assert read_sitemap(path) == []
        assert not path.exists()
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == {
        "sitemap.json.corrupt": b"one",
        "sitemap.json.corrupt-2": b"two",
        "sitemap.json.corrupt-3": b"three",
    }


def test_crawl_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LYNX_ENV_FILE", str(tmp_path / "none"))
    s = CrawlSettings()
    assert (s.crawl_max_pages, s.crawl_max_depth, s.crawl_delay_s) == (1000, 3, 0.2)
    assert (s.crawl_concurrency, s.crawl_threshold) == (7, "low")
    assert issubclass(Settings, CrawlSettings)


def test_a_default_port_names_the_same_page() -> None:
    plain = CrawlRules(start_urls=("http://example.test/",), allowed_domains=("example.test",))
    for given, same in (
        ("https://example.test:443/a?b=c:443/d", "https://example.test/a?b=c:443/d"),
        ("HTTPS://example.test:443", "HTTPS://example.test"),
        ("http://example.test:80/a", "http://example.test/a"),
        ("https://example.test:4430/a", "https://example.test:4430/a"),
        ("http://example.test:443/a", "http://example.test:443/a"),
        ("https://example.test/a:443/b", "https://example.test/a:443/b"),
    ):
        assert normalize(plain, given) == same


def test_a_second_name_of_the_site_is_rewritten() -> None:
    rules = CrawlRules(
        start_urls=("https://www.example.test/",),
        allowed_domains=("www.example.test",),
        https_only=True,
        host_aliases=(("example.test", "www.example.test"),),
    )
    assert CrawlRules.model_validate_json(rules.model_dump_json()) == rules
    for given, same in (
        ("http://Example.test:80/a?u=http://b", "https://www.example.test/a?u=http://b"),
        ("https://example.test", "https://www.example.test"),
        ("https://www.example.test/a", "https://www.example.test/a"),
        ("https://other.example.test/a", "https://other.example.test/a"),
        ("https://example.test.evil.test/a", "https://example.test.evil.test/a"),
        ("https://example.test@evil.test/a", "https://example.test@evil.test/a"),
    ):
        assert normalize(rules, given) == same
