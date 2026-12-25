"""What is particular to nitt.edu: its addresses, what a crawl fetches and keeps, and how to
tell an error page."""

from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit

from lynxlib.crawl import CrawlRules, classify
from nitt.superseded import SUPERSEDED

SITE_URL = "https://www.nitt.edu"
# Where notices and their files may be fetched from, subdomains included. A crawl stays narrower.
SITE_DOMAINS = ("nitt.edu",)
NOTICES_URL = f"{SITE_URL}/home/academics/notices/"
PREVIOUS_NOTICES_URL = f"{NOTICES_URL}previous_notices/"
PREVIOUS_NOTICES_SINCE = 2025  # older ones are mostly exam schedules and deadlines long past
# Previous notices without a year in their name that are recent, by their files' dates.
_RECENT_WITHOUT_YEAR = frozenset(
    {
        "UG_Name Correction for First Year Students.pdf",
        "ABC ID creation for first year students_Revised.pdf",
        "Circular_Thesis Submission Portal (PG).pdf",
        "PG Summer Internship_Industrial Training_Academic Attachment .pdf",
        "Circular_PC and TC_NoDues_PG.pdf",
    }
)
CONTENT = "div.inner-content"  # the main content of a page, without menus and footers
CLUTTER = 'a[href*="+login"]'  # "Faculty Login to Edit", on every page of the faculty

_CLASSIFY_PROMPT = """\
You are a relevance classifier for a university website (NIT Trichy / NITT).
Classify the following page into EXACTLY one of: HIGH, LOW, or SKIP.

Definitions:
- HIGH: Core academic or administrative content that a student, faculty member, or
        prospective applicant would directly need.
        Examples: course syllabus pages, exam schedules, admission notices, faculty
        profiles, department pages, academic calendar, placement statistics, research
        centre pages, fee structure, official notices/circulars, hostel regulations,
        library access info, contact directories, NIRF ranking data, IQAC reports.

- LOW:  Mildly relevant content — useful for context but not core information.
        Examples: annual events archives, student club pages, outreach programme
        summaries, old news items, college history overview, sports achievements,
        general institute announcements that are not academic notices.

- SKIP: Completely irrelevant or harmful to index.
        Examples:
          • Commercial tenders, GeM purchase orders, quotations for lab equipment
          • JRF/SRF/project staff recruitment PDFs (not faculty positions)
          • Stores and Purchase section
          • Login/logout pages, error pages, pure navigation stubs
          • Image galleries with no text content
          • Social media share links
          • Pages whose body text says "The requested page does not exist."
          • Broken pages or HTTP error pages
          • External job boards unrelated to NITT academics
          • Pure PDF lists with no accompanying text explanation

Page URL: {url}
Page Title: {title}
Content Preview (first 1500 chars):
{content_preview}

Respond with ONLY one word: HIGH, LOW, or SKIP."""

RULES = CrawlRules(
    start_urls=(f"{SITE_URL}/home/",),
    allowed_domains=("www.nitt.edu",),
    https_only=True,  # the site links to the same page over http and https
    host_aliases=(("nitt.edu", "www.nitt.edu"),),  # and with and without "www"
    # Answered with 200 and "The requested page does not exist."
    dead_paths=(
        "/home/about/visions/",
        "/home/about/history/",
        "/home/students/welfare/",
        "/home/research/",  # the real section is /home/rc/
        *SUPERSEDED,
    ),
    blocked_paths=(
        # Tenders, procurement, Stores & Purchase: the biggest noise source.
        r"/other/tenders",
        r"/administration/sp(/|$)",
        r"/Stores[-_]GeM[-_]",
        r"/NIT_T[-_]Tender",
        r"[-_]Tender[-_]\d{4}",
        r"/GeM[-_]Bid",
        r"/Quotation[-_]\d",
        # Staff advertisements, RTI officer listings, webteam credit pages, stubs.
        r"/other/jobs",
        r"/righttoinfoact/",
        r"/home/webteam(/|$)",
        r"/departments/[^/]+/webteam(/|$)",
        r"/departments/[^/]+/home(/|$)",
        # Plone CMS action URLs: /+search, /+login, /@@search, /@navigation ...
        r"/\+[a-z]",
        r"/@@?[a-z]",
        # Volume control: large families of little use to students.
        # Faculty profile roots are still crawled.
        r"/departments/faculty/",
        r"/faculty/[^/]+/.+",
        r"/students/events/",
        r"/fees_section/previous",
        # Of alumni relations: only scholarships and the forms of international students.
        r"/home/id/(?!$|scholarship|cform|rect|results_)",
        # Superseded lists of whom to call.
        r"/antiragging/(?=.*(squad|commit)).*(20(1\d|2[0-4])|_22\.)",
        r"/iday",
        r"/rc/q1journals",
        r"/icsr/teqip3",
        r"/nirf/.*(?<!\d)20(1\d|2[0-4])(?!\d)",  # NIRF submissions before 2025
        # What any site has and nobody asks about.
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
    # PDFs are most of the site, so one must look like core content to be fetched.
    pdf_allow=(
        r"curriculum|syllabus|regulation|rules|ordinance|fee|calendar|time[-_ ]?table"
        r"|brochure|prospectus",
        r"admission|policy|nirf|annual[-_]report|circular|notice|scholarship|holiday",
        r"placement|exam|hostel|conduct|disciplin|\borcr[-_]|\bair[-_]\d{4}",
        r"ragging|insurance|reimbursement|student[-_ ]aid|/cform/|\bmenu\b|messes|webmail"
        r"|social[-_ ]media",
        # Whole sections for students: forms, procedures, schedules, whatever a file is called.
        r"/academics/(schedule|classroom|orientation|formats|(transcript|ug|pg|ms_and_phd)_section"
        r"|internship|industrial_lectures|project_work[^/]*|thesis_submission|nptel[^/]*)/[^/]+$",
        r"/home/(transcript|no-dues|(duplicate|old)-(degree|certificates)|educational-verif|fa-guid)",
    ),
    # Or a link must say so: many files are named like "doc_123.pdf".
    pdf_allow_link_text=(
        r"\b(curricul(um|a)|syllab(us|i)|regulations?|rules|ordinances?|fees?|calendar"
        r"|time[- ]?tables?|brochure|prospectus|admissions?|polic(y|ies)|nirf|annual\s+report"
        r"|circulars?|notices?|scholarships?|holidays?|placements?|exam(s|inations?)?|hostels?"
        r"|conduct|disciplin(e|ary)|orcr"
        r"|(anti[- ]?)?ragging|insurance|reimbursement|mess\s+menu|student\s+aid)\b",
    ),
    pdf_min_year=2020,  # an older year in a file name marks an archived document
    # These apply until replaced, however old: curricula to the batches still running.
    # In alumni scholarships the year is that of the batch that gives them.
    pdf_year_exempt=(
        r"/curriculum/",
        r"regulation|ordinance|rules|conduct|disciplin",
        r"/home/id/",
    ),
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
    dead_page_text=(  # the site returns 200 for broken pages
        "The requested page does not exist.",
        "The requested URL was not found on this server.",
        "404 Not Found",
        "Page Not Found",
        "No page found",
        "Oops! This page does not seem to exist",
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
        r"chemicals?[-_]",  # lab procurement filed by material
        r"consumables?[-_]",
        r"jrf",  # research staff hiring
        r"srf",
        r"\bra[-_]",
        r"project[-_]staff",
        r"apprentice",
        r"logo(?!s)",  # templates and blank forms; LOGOS is a building
        r"diamond[-_]jubilee",
        r"certificate[-_]template",
        r"form[-_]\d+(?<!20\d\d)(?!\d)",  # by number; "Form_2026" is a current one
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
        r"\bair[-_]\d{4}",  # admission rank data
        r"\borcr[-_]",
    ),
    classify_prompt=_CLASSIFY_PROMPT,
)

# A short notice that only links a PDF is a real page, so no least length here.
_ERROR_PAGES_ONLY = RULES.model_copy(update={"min_text_chars": 0})


def is_dead_page(html: str) -> bool:
    """Whether a page served with status 200 says near its top that it does not exist."""
    label, _ = classify(
        _ERROR_PAGES_ONLY, url=SITE_URL, status=200, content_type="text/html", body_text=html
    )
    return label == "skip"


def is_recent_notice(url: str) -> bool:
    """Whether a notice of the previous list is still worth reading, by its file name."""
    name = unquote(urlsplit(url).path).rsplit("/", 1)[-1]
    years = [int(year) for year in re.findall(r"(?<!\d)20[0-3]\d(?!\d)", name)]
    return max(years, default=0) >= PREVIOUS_NOTICES_SINCE or name in _RECENT_WITHOUT_YEAR
