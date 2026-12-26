"""Trackers: the library's saved searches over the jobs index. New jobs are told of twice,
each apart from the other: in a daily mail, and in the notifications of the website.

A tracker's filters are those of a search, `query.FILTERS`.
"""

from __future__ import annotations

import html
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from jobs.app import Jobs
from jobs.index import JobSource, max_age, sync_index
from jobs.query import JOBS
from jobs.settings import JobSettings
from lynxlib.alerts.digest import Alerts, Mail
from lynxlib.alerts.inbox import InboxItem, InboxSource, saved_matches
from lynxlib.alerts.local import LocalMatcher
from lynxlib.alerts.mail import Mailer, SmtpMailer
from lynxlib.alerts.schedule import run_loop
from lynxlib.core.repeat import repeat
from lynxlib.deps import Deps
from lynxlib.search.local import LocalIndex
from lynxlib.search.local_sync import serve_local

_RETRY_S = 60.0


def _about(job: Mapping[str, Any], between: str) -> str:
    return between.join(
        " ".join(v.split()) for k in ("company", "location", "salary_text") if (v := job[k])
    )


def new_jobs(jobs: Jobs) -> InboxSource:
    """What a person's trackers found, for the notifications of the website."""

    def item(job: Mapping[str, Any], at: datetime) -> InboxItem:
        return InboxItem(job["id"], " ".join(job["title"].split()), at, _about(job, ", "))

    return saved_matches(jobs.deps.db, LocalMatcher(jobs.index), item)


def digest_mail(matches: Sequence[Mapping[str, Any]], total: int, base_url: str) -> Mail:
    """The new jobs, each with its employer, place and pay, linked to where one applies."""
    heading = f"{total} new job{'' if total == 1 else 's'} for your trackers"
    lines, items = [heading, ""], []
    for job in matches:
        title = " ".join(job["title"].split())
        about = _about(job, " · ")
        url = job["url"] if job["url"].lower().startswith(("http://", "https://")) else ""
        lines += [f"- {title}", f"  {about}", *([f"  {url}"] if url else [])]
        name = html.escape(title)
        link = f'<a href="{html.escape(url)}">{name}</a>' if url else name
        items.append(f"<li>{link}<br>{html.escape(about)}</li>")
    body = f"<h2>{heading}</h2><ul>{''.join(items)}</ul>"
    if more := total - len(matches):
        lines.append(f"and {more} more")
        body += f"<p>and {more} more</p>"
    lines += ["", f"Change your trackers: {base_url}"]
    body += f'<p><a href="{html.escape(base_url)}">Change your trackers</a></p>'
    return Mail(heading, "\n".join(lines), f"<html><body>{body}</body></html>")


async def run_digests(deps: Deps, settings: JobSettings, *, mailer: Mailer | None = None) -> None:
    """Mail everyone's new jobs once a day, until cancelled, with an index of its own."""

    async def send() -> bool:
        # First, as the digests of a day fail for good on an index that is behind.
        await sync_index(deps.db, settings, deps.clock)
        index = LocalIndex(settings.jobs_index_path, JOBS, deps.clock)
        alerts = Alerts(
            deps.db,
            LocalMatcher(index),
            digest_mail,
            mailer or SmtpMailer(deps.settings),
            deps.clock,
            deps.settings,
        )
        every_s, oldest = settings.jobs_index_sync_s, max_age(settings)
        async with serve_local(
            index, deps.db, JobSource(), deps.clock, every_s=every_s, max_age=oldest
        ):
            await run_loop(alerts)
        return False

    await repeat("digests", _RETRY_S, send, rest_s=_RETRY_S)
