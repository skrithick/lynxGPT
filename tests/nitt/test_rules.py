"""NITT's crawl rules: which URLs are fetched and how a fetched page is labelled."""

from __future__ import annotations

import pytest

from lynxlib.crawl import classify, drop_reason, fill_prompt, normalize
from nitt.rules import CONTENT, NOTICES_URL, PREVIOUS_NOTICES_URL, RULES, is_dead_page

SITE = "https://www.nitt.edu/home/"

DROPPED = [
    # junk every site has
    "login/", "gallery/", "search/", "webmail/", "about/+login", "erp/", "tag/x",
    # files that are not pages
    "logo.png", "style.css", "script.js", "archive.zip", "video.mp4", "font.woff2", "data.xml",
    "report.docx",
    # tenders and procurement
    "other/tenders/",
    "other/tenders/CHE_CHEMICALS_SEP_2026.pdf",
    "other/tenders/Stores-GeM-PO-2025-26.pdf",
    "other/tenders/NIT_T-Tender-EE-2024.pdf",
    "administration/sp/",
    "administration/sp/annual_procurement.html",
    "Stores-GeM-2026/batch1.pdf",
    "GeM-Bid-2024-Notice.pdf",
    # the jobs tree, webteam, stubs, RTI
    "other/jobs/", "other/jobs/index.html", "other/jobs/previous/", "other/jobs/pop/index.html",
    "contact/+search", "students/clubsnassocs/+view", "+edit", "@@search", "@navigation",
    "webteam/", "webteam/index.html",
    "academics/departments/cse/webteam/",
    "academics/departments/ece/webteam/index.html",
    "academics/departments/mech/home/",
    "righttoinfoact/", "righttoinfoact/officers/",
    # pages the site answers with 200 and no content
    "about/visions/", "about/history/", "students/welfare/", "research/", "Research",
    # volume control
    "academics/departments/faculty/jana.pdf",
    "academics/departments/physics/Faculty/ashok/publications/",
    "students/events/press/Haripriya.pdf",
    "academics/fees_section/previous/old.html",
    "academics/nirf/2.%20NIRF%202022%20Engineering.pdf",
    "academics/scholarships/CSS-2014.pdf",
    # PDFs that do not look like core content, or are old
    "ICNGM2026.pdf",
    "scholarship-alumini-2012.pdf",
    "students/circulars/circular-2014.pdf",
    "students/clubsnassocs/poster.pdf",
]  # fmt: skip

FETCHED = [
    "", "academics/", "notices/notice.html", "departments/cse/", "contact.php",
    "admissions/btech/", "rc/", "iqac/", "nirf/", "students/facilitiesnservices/",
    "docs/fee_structure.pdf",
    "administration/annualreports/Annual_Report_2024-25.pdf",
    "academics/departments/physics/Faculty/ashok/",
    "academics/curriculum/Flexible-Curricula-B.Tech-2019-Onwards-v2.pdf",
    "academics/nirf/nirf2025/NIRF%202025.pdf",
    "Holidays-2026.pdf",
    # sections that students ask about
    "students/circulars/", "students/circulars/hostel-2026.pdf",
    "academics/scholarships/", "academics/scholarships/CSS-2025.pdf",
    "academics/fee_details/btech.html",
    "students/clubsnassocs/", "students/clubsnassocs/spider/",
    "students/facilitiesnservices/hostelsnmess/HOSTEL_FEES.pdf",
    # PDFs whose names say what students look for
    "docs/Placement-Report-2023-24.pdf", "docs/Exam-Schedule-Sem7.pdf",
    "docs/Students_Conduct.pdf", "docs/ORCR_2025.pdf", "docs/AIR_2025.pdf",
    # rules apply until replaced, however old
    "docs/BTech_Regulations_2019.pdf", "docs/Ordinance-2015.pdf",
]  # fmt: skip


@pytest.mark.parametrize(
    ("path", "dropped"), [(p, True) for p in DROPPED] + [(p, False) for p in FETCHED]
)
def test_which_urls_are_fetched(path: str, dropped: bool) -> None:
    assert (drop_reason(RULES, SITE + path) is not None) is dropped


@pytest.mark.parametrize(
    "link_text",
    [
        "Back to Top", "BACK TO TOP", "Skip to Main Content", "Share on Facebook",
        "Print This Page", "Follow us on Twitter", "Tenders", "View Tenders", "Quotation Notice",
        "Purchase Order", "GeM Bid", "Procurement Details", "Stores & Purchase",
        "JRF Advertisement", "Project Staff Recruitment",
    ],
)  # fmt: skip
def test_links_dropped_by_their_text(link_text: str) -> None:
    assert drop_reason(RULES, SITE + "page.html", link_text) == "blocked link text"
    assert drop_reason(RULES, SITE + "page.html", "Academics") is None


@pytest.mark.parametrize(
    ("link_text", "fetched"),
    [
        ("CSE Syllabus", True), ("Fee structure 2026-27", True), ("B.Tech Curricula", True),
        ("Examinations", True), ("Time Table", True), ("Hostel allotment", True),
        ("Click here", False), ("Coffee with the Director", False), ("", False),
        ("Tender notice", False),
    ],
)  # fmt: skip
def test_a_link_can_say_what_its_pdf_is(link_text: str, fetched: bool) -> None:
    assert (drop_reason(RULES, SITE + "docs/doc_123.pdf", link_text) is None) is fetched


def test_only_the_institute_site_is_crawled_over_https() -> None:
    assert RULES.start_urls == (SITE,)
    assert drop_reason(RULES, "https://example.org/home/") == "domain not allowed"
    assert normalize(RULES, "http://www.nitt.edu/home/a") == SITE + "a"


def test_addresses() -> None:
    assert NOTICES_URL == "https://www.nitt.edu/home/academics/notices/"
    assert PREVIOUS_NOTICES_URL == NOTICES_URL + "previous_notices/"
    assert CONTENT == "div.inner-content"


@pytest.mark.parametrize(
    ("name", "label"),
    [
        ("CHE_CHEMICALS_SEP_2026", "skip"), ("Stores-GeM-PO-2025-26", "skip"),
        ("GeM-Bid-2024-Notice", "skip"), ("JRF_Advertisement_CSE_2024", "skip"),
        ("SRF_Recruitment_ECE", "skip"), ("RA_Position_Physics", "skip"),
        ("Project_Staff_ME_2025", "skip"), ("Apprentice_Training_2024", "skip"),
        ("Stores_Annual_Procurement_2024", "skip"), ("NIT_T-Tender-EE-2024", "skip"),
        ("Corrigendum_Tender_1", "skip"), ("Lab_Consumables_Purchase", "skip"),
        ("NIT-diamond-jubilee-logo", "skip"), ("logo_NITT_2024", "skip"),
        ("Syllabus_BTech_CSE_2024", "high"), ("Curriculum_2023-24", "high"),
        ("Ordinance_MTech", "high"), ("Regulation_PhD_2022", "high"),
        ("Admission-Notice-2025", "high"), ("Fee-Structure-2024-25", "high"),
        ("Academic-Calendar-2025", "high"), ("Exam-Schedule-Sem7", "high"),
        ("Timetable_EEE_2024", "high"), ("Circular_Library_Access", "high"),
        ("Notice_Hostel_Rules", "high"), ("Brochure_Admissions_2025", "high"),
        ("Prospectus_2025-26", "high"), ("Placement-Report-2023-24", "high"),
        ("NIRF_Data_2025", "high"), ("Annual-Report-2024-25", "high"),
        ("lecture_notes", None), ("faculty_achievements", None), ("department_overview", None),
    ],
)  # fmt: skip
def test_pdfs_labelled_by_name(name: str, label: str | None) -> None:
    got, _ = classify(
        RULES, url=f"{SITE}docs/{name}.pdf", status=200,
        content_type="application/pdf", body_text="",
    )  # fmt: skip
    assert got == label


LONG = "The B.Tech curriculum covers engineering fundamentals across all branches and semesters."


@pytest.mark.parametrize(
    ("status", "body", "label"),
    [
        (404, "Not found.", "skip"),
        (200, "The requested page does not exist. " + LONG, "skip"),
        (200, "Page Not Found " + LONG, "skip"),
        (200, "   ", "skip"),
        (200, LONG, None),
    ],
)
def test_pages_labelled_by_status_and_text(status: int, body: str, label: str | None) -> None:
    html = f"<html><title>NIT</title><body>{body}</body></html>"
    got, _ = classify(
        RULES, url=SITE + "x/", status=status, content_type="text/html", body_text=html
    )
    assert got == label


def test_the_prompt_carries_the_page() -> None:
    html = f"<html><title>B.Tech Programmes</title><body>{LONG}</body></html>"
    prompt = fill_prompt(RULES, url=SITE + "btech/", content_type="text/html", body_text=html)
    assert prompt is not None
    assert prompt.startswith("You are a relevance classifier for a university website (NIT Trichy")
    assert f"Page URL: {SITE}btech/\nPage Title: B.Tech Programmes\n" in prompt
    assert LONG in prompt
    assert prompt.endswith("Respond with ONLY one word: HIGH, LOW, or SKIP.")


def test_a_short_notice_that_only_links_a_pdf_is_not_dead() -> None:
    assert not is_dead_page('<div class="inner-content"><a href="/a.pdf">Circular</a></div>')
    assert not is_dead_page("")


@pytest.mark.parametrize("signal", RULES.dead_page_text)
def test_error_pages_served_as_200(signal: str) -> None:
    assert is_dead_page(f"<html><body><h1>{signal}</h1></body></html>")


def test_only_the_top_of_a_page_marks_it_dead() -> None:
    assert not is_dead_page(f"<p>{'word ' * 400}</p><p>Page Not Found</p>")
    assert not is_dead_page("<p>\x00\ud800 broken <<<")


@pytest.mark.parametrize(
    ("url", "fetched"),
    [
        ("https://nitt.edu/home/admissions/phd/FAQs_Admissions_2027.pdf", True),
        ("https://www.nitt.edu:443/home/id/", True),
        ("https://www.nitt.edu/home/id/scholarship/RECT89_Student_Aid_Fund_2026-27.pdf", True),
        ("https://www.nitt.edu/home/id/Results_1978_EWS_Student_Aid_fund.pdf", True),
        ("https://www.nitt.edu/home/id/cform/Bonafide%20certificate%20template.pdf", True),
        ("https://www.nitt.edu/home/id/awardees/", False),
        ("https://www.nitt.edu/home/id/DAA-Application-2025-Ext.pdf", False),
        ("https://www.nitt.edu/home/students/antiragging/Where-can-I-get-help.pdf", True),
        ("https://www.nitt.edu/home/students/antiragging/Anti_Ragging_Committee2025.pdf", True),
        ("https://www.nitt.edu/home/students/antiragging/Anti_Ragging_Committee2024.pdf", False),
        ("https://www.nitt.edu/x/antiragging/Anti Ragging 2024-25 faculty squad.pdf", False),
        ("https://www.nitt.edu/x/antiragging/AntiRagging_Commitee_contact_Nov_2022.pdf", False),
        ("https://www.nitt.edu/home/students/insurance_forms/Claim_Process.pdf", True),
        ("https://www.nitt.edu/home/MENU-NITT-MESSES.pdf", True),
        ("https://www.nitt.edu/x/Hostel_Accommodation_Application_Form_2026_Aug.pdf", True),
        ("https://www.nitt.edu/home/Students_Quick_Start_Guide_OCTA_Webmail.pdf", True),
        ("https://www.nitt.edu/home/righttoinfoact/employees-list-dec2026.pdf", False),
        (
            "https://www.nitt.edu/home/academics/schedule/Academic%20Schedule_MBA_July%202026.pdf",
            True,
        ),
        (
            "https://www.nitt.edu/home/academics/transcript_section/Procedure%20to%20obtain%20Transcript.pdf",
            True,
        ),
        ("https://www.nitt.edu/home/academics/ms_and_phd_section/Synopsis_Guidelines.pdf", True),
        ("https://www.nitt.edu/home/NO-DUES-v2.pdf", True),
        ("https://www.nitt.edu/home/academics/classroom/Class_Rooms_2026-27_LOGOS.pdf", True),
        ("https://www.nitt.edu/home/academics/curriculum/M.Tech-CS-CS-2016.pdf", False),
        (
            "https://www.nitt.edu/home/academics/calendar/Academic-Calender-July-2023-UG-v2.pdf",
            False,
        ),
        (
            "https://www.nitt.edu/home/academics/calendar/Academic_Calendar_MS_PhD_Jan_2023.pdf",
            True,
        ),
    ],
)
def test_what_a_check_by_hand_found_missing(url: str, fetched: bool) -> None:
    url = normalize(RULES, url)
    assert (drop_reason(RULES, url) is None) is fetched
    assert not fetched or classify(
        RULES, url=url, status=200, content_type="application/pdf", body_text=""
    )[0] in (None, "high")
