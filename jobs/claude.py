"""What Claude is asked when it is to write a scraper for a site the other tiers could not read."""

from __future__ import annotations

from lynxlib.agent.handoff import REPORTS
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

# How often a script is run for Claude while it works on it. Each run reads the whole site.
MAX_TRIES = 8
WORKS = "WORKS"

DELIVER_TESTED = f"""\
Write the whole script to `{{script}}`; change nothing else. My server tests it on the real site,
from the machine and with the library it will run with later. You are not done before it works:
1. Commit the script and open the pull request, not as a draft. That starts the test, so open it
   as soon as the script is written, and don't wait until you are sure of it.
2. Wait for the report. ISSUE is the issue's number, SHA the full id of the commit you pushed. Run
   this with a timeout of 10 minutes, and again until there is a report, for up to an hour:
   for i in $(seq 55); do git fetch -q origin HEAD; git show FETCH_HEAD:{REPORTS}/ISSUE/SHA.md \
     2>/dev/null && break; sleep 10; done
3. If it starts with {WORKS}, the script is live, my server merges the pull request and you are
   done. If not, find the cause, correct the script, push to the same branch and go back to 2. Do
   not stop there and do not open another pull request. At most {MAX_TRIES} commits are tested.
A test is also a way to look at a site that refuses your machine: what the script passes to ctx.log,
or raises as an error, is in the report. If no report comes within an hour, say so in a comment on
the pull request and leave it open. Only if the reports show that the site can't be scraped, or it
lists no jobs in India, comment on the issue why, and close it and the pull request."""


def request_for(
    company: str,
    url: str,
    seen: PageSource,
    failures: list[str],
    script: str,
    failed: Tried | None = None,
    *,
    tested: bool = False,
) -> str:
    """The whole request. `script` is the path the scraper goes to, `failed` an earlier try. With
    `tested`, each commit is tried and reported on before the scraper is taken in."""
    if not tested:
        deliver = DELIVER.format(script=script)
        return request_text(
            TASK, company, url, seen, failures, deliver=deliver, words=WORDS, failed=failed
        )
    return request_text(
        TASK,
        company,
        url,
        seen,
        failures,
        deliver=DELIVER_TESTED.format(script=script),
        words=WORDS,
        failed=failed,
        testing="you can't run the script yourself, but my server runs it for you, as told below",
    )
