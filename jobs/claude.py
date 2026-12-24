"""What Claude is asked when it is to write a scraper for a site the other tiers could not read."""

from __future__ import annotations

from lynxlib.agent.oneshot import Tried, request_text
from lynxlib.agent.task import Field, ScrapeTask
from lynxlib.listing.source import PageSource

RULES = """\
List only jobs in India: ask the site for India if it can, or filter by location in the script.
- `ats_id`: the site's own stable id for the job, as text. Give it whenever there is one, and put
  it on the item before ctx.fetch_details, which skips the jobs whose text is stored already.
- `location`: as the site writes it, "; " between several places.
- `description`: the full job text as HTML, structure kept: `str(tag)`, the API's own HTML, or
  ctx.page_description(html, selector, schema_type="JobPosting", fields=TEXT, as_html=True) with
  TEXT = {"description": "", "responsibilities": "Responsibilities", "qualifications":
  "Qualifications", "experienceRequirements": "Experience"}. Join parts as `<h3>Heading</h3>` +
  part. Never flatten it with get_text or ctx.clean.
- `posted_date`: as the site gives it: a date, "3 days ago", or whole seconds or milliseconds
  since 1970. ctx.schema_data(html, "JobPosting") often has it as `datePosted`.
- `company`: only if the site lists jobs of several employers.
Leave a key out when the site doesn't say. Don't pass max_pages: a list cut short is stored as
incomplete. Let errors propagate unless you can recover: a job that is silently missing is worse
than a failure."""

TASK = ScrapeTask(
    noun="job",
    plural="jobs in India",
    fields=(
        Field("ats_id"),
        Field("location"),
        Field("description"),
        Field("posted_date"),
        Field("job_type"),
        Field("experience_level"),
        Field("salary_text"),
        Field("company"),
        Field("skills", many=True),
    ),
    title_keys=("title",),
    url_keys=("url",),
    text_field="description",
    schema_type="JobPosting",
    rules=RULES,
)
# What the page's own scripts may call its jobs.
WORDS = ("position", "opening", "career")

DELIVER = """\
Write the whole script to `{script}`; change nothing else. Open the pull request once it is
finished, not as a draft, and say in its description how the script works and what could break
it. If the site can't be scraped, or lists no jobs in India, write no script: comment on the issue
why, and close it."""


def request_for(
    company: str,
    url: str,
    seen: PageSource,
    failures: list[str],
    script: str,
    failed: Tried | None = None,
) -> str:
    """The whole request. `script` is the path the scraper goes to, `failed` an earlier try."""
    deliver = DELIVER.format(script=script)
    return request_text(
        TASK, company, url, seen, failures, deliver=deliver, words=WORDS, failed=failed
    )
