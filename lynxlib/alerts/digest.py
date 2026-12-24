"""The digest: each person's new matches, mailed once.

A record is new while its `first_seen_at` is after the end of the person's last digest, which
lies `COMMIT_MARGIN` before the time of that run. A digest
is claimed as a `sending` row in one short transaction, sent with no transaction open, and marked
`sent` or `failed` in another, so that a second run neither waits for a mail server nor sends the
same mail. A failed digest does not move the person's window, so the next run has the same records.
"""

from __future__ import annotations

import html
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import ScalarSelect, func, insert, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from lynxlib.accounts.models import User
from lynxlib.alerts.mail import Mailer, build_message, describe_failure
from lynxlib.alerts.models import DigestLog, SavedSearch
from lynxlib.alerts.saved import ENROLLED, match_condition
from lynxlib.alerts.settings import AlertSettings
from lynxlib.core.clock import Clock
from lynxlib.core.errors import LynxError
from lynxlib.core.log import get_logger
from lynxlib.db import Database
from lynxlib.search.queries import SearchType

log = get_logger("alerts")

SENDING_TIMEOUT = timedelta(minutes=15)  # an older `sending` row is from a run that died
# `sync` stamps `first_seen_at` with the time it was given and commits later. A window that reached
# up to now would pass over a row not yet committed, so records newer than this wait for the next.
COMMIT_MARGIN = timedelta(minutes=10)
_DONE = ("sent", "empty")  # the statuses that move a person's window


@dataclass(frozen=True)
class Mail:
    subject: str
    text: str
    html: str


# (matches, how many there are in all, the app's base URL) -> the mail. A match is a record's
# `id`, title and summary columns by name; `matches` may be fewer than there are in all.
DigestTemplate = Callable[[Sequence[Mapping[str, Any]], int, str], Mail]


class Matcher(Protocol):
    """Finds the new records of saved searches somewhere else than in the record's own table, such
    as `alerts.local.LocalMatcher`."""

    def condition(self, filters: Mapping[str, Any], words: Sequence[str]) -> Any:
        """A saved search, ready for `find`. Raises if it no longer works, or would match every
        record."""

    async def find(
        self, conditions: Sequence[Any], start: datetime, end: datetime, limit: int
    ) -> tuple[list[dict[str, Any]], int]:
        """The first of the records new in (start, end] that meet any condition, as the template
        takes them with their `id`, and how many there are. Raises if it cannot see all of them
        yet: the digest then fails, and the next run asks for them again."""


@dataclass(frozen=True)
class Alerts:
    """What the digests of one record type are made with."""

    db: Database
    search: SearchType | Matcher
    template: DigestTemplate
    mailer: Mailer
    clock: Clock
    settings: AlertSettings


@dataclass
class DigestSummary:
    users: int = 0
    sent: int = 0
    empty: int = 0
    failed: int = 0
    dry_run: int = 0


@dataclass(frozen=True)
class _Claim:
    log_id: int
    email: str
    matches: list[dict[str, Any]]
    total: int


def plain_template(search: SearchType, url: str | None = "url") -> DigestTemplate:
    """A list of the matches by their title, linked where the `url` column holds a web address.
    Pass `url=None` for a list without links."""
    title = search.title
    if url is not None and url not in (title, *search.summary):
        raise ValueError(f"no {url!r} in the search type's summary to link to; pass url=None")

    def render(matches: Sequence[Mapping[str, Any]], total: int, base_url: str) -> Mail:
        heading = f"{total} new match{'' if total == 1 else 'es'} for your saved searches"
        lines = [heading, ""]
        items = []
        for match in matches:
            name = " ".join(str(match[title] or "").split())
            link = str(match[url] or "") if url else ""
            if not link.lower().startswith(("http://", "https://")):
                link = ""
            lines.append(f"- {name}" + (f"\n  {link}" if link else ""))
            label = html.escape(name)
            items.append(f'<a href="{html.escape(link)}">{label}</a>' if link else label)
        body = f"<h2>{heading}</h2><ul>" + "".join(f"<li>{i}</li>" for i in items) + "</ul>"
        if more := total - len(matches):
            lines.append(f"and {more} more")
            body += f"<p>and {more} more</p>"
        manage = f"{base_url.rstrip('/')}/notifications"
        lines += ["", f"Manage your saved searches: {manage}"]
        body += f'<p><a href="{html.escape(manage)}">Manage your saved searches</a></p>'
        return Mail(heading, "\n".join(lines), f"<html><body>{body}</body></html>")

    return render


def window_end_of(user_id: Any) -> ScalarSelect[datetime]:
    """Where the person's last digest ended; no row, no value."""
    return (
        select(func.max(DigestLog.window_end))
        .where(DigestLog.user_id == user_id, DigestLog.status.in_(_DONE))
        .scalar_subquery()
    )


def _conditions(alerts: Alerts, searches: Sequence[SavedSearch]) -> list[Any]:
    out: list[Any] = []
    st = alerts.search
    for saved in searches:
        try:
            if isinstance(st, SearchType):
                out.append(match_condition(st, saved.filters, saved.title_words))
            else:
                out.append(st.condition(saved.filters, saved.title_words))
        except Exception as exc:  # the app's filters have changed since it was saved
            log.warning(
                "digest.search_skipped",
                "A saved search no longer works",
                user_id=saved.user_id,
                saved_search_id=saved.id,
                reason=exc.message if isinstance(exc, LynxError) else type(exc).__name__,
            )
    return out


async def _find_matches(
    s: AsyncSession,
    alerts: Alerts,
    conditions: list[Any],
    start: datetime,
    end: datetime,
) -> tuple[list[dict[str, Any]], int]:
    """The first of the records first seen in (start, end] that meet any condition, and how many
    there are."""
    st = alerts.search
    if not isinstance(st, SearchType):
        return await st.find(conditions, start, end, alerts.settings.digest_max_records)
    table = st.table
    await s.execute(text("SET LOCAL jit = off"))  # avoids a one-off JIT delay on big OR queries
    names = list(dict.fromkeys(("id", st.title, *st.summary)))
    statement = (
        select(*(table.c[n] for n in names), func.count().over().label("_total"))
        .where(table.c.first_seen_at > start, table.c.first_seen_at <= end, or_(*conditions))
        .order_by(table.c[st.title], table.c.id)
        .limit(alerts.settings.digest_max_records)
    )
    rows = (await s.execute(statement)).mappings().all()
    matches = [{n: row[n] for n in names} for row in rows]
    return matches, rows[0]["_total"] if rows else 0


async def _claim(alerts: Alerts, user_id: int, dry_run: bool) -> _Claim | str | None:
    """A mail to send, the status of a digest that needs none, or None to leave the person."""
    async with alerts.db.session() as s, s.begin():
        lock = func.pg_advisory_xact_lock(func.hashtext("lynxlib.alerts:digest"), user_id)
        await s.execute(select(lock))
        now = alerts.clock.now()
        email = await s.scalar(select(User.email).where(User.id == user_id))
        mine = select(SavedSearch).where(SavedSearch.user_id == user_id, *ENROLLED)
        searches = list((await s.scalars(mine.order_by(SavedSearch.id))).all())
        if email is None or not searches:
            return None
        if not dry_run:
            sending = (DigestLog.user_id == user_id, DigestLog.status == "sending")
            await s.execute(
                update(DigestLog)
                .where(*sending, DigestLog.created_at <= now - SENDING_TIMEOUT)
                .values(status="failed", error="not finished in time")
            )
            if await s.scalar(select(DigestLog.id).where(*sending).limit(1)) is not None:
                return None
        conditions = _conditions(alerts, searches)
        if not conditions:  # the window stays, so nothing is lost when the searches work again
            return None
        earliest = min(saved.created_at for saved in searches)
        ended = await s.scalar(select(window_end_of(user_id)))
        start = max(ended, earliest) if ended else earliest
        end = max(now - COMMIT_MARGIN, start)  # a search saved within the margin: nothing yet
        matches, total = await _find_matches(s, alerts, conditions, start, end)
        status = "dry_run" if dry_run else "sending" if matches else "empty"
        log_id = await s.scalar(
            insert(DigestLog)
            .values(
                user_id=user_id,
                status=status,
                window_start=start,
                window_end=end,
                record_count=len(matches),
                record_ids=[m["id"] for m in matches],
                created_at=now,
            )
            .returning(DigestLog.id)
        )
    if status != "sending":
        return status
    assert log_id is not None
    return _Claim(log_id, email, matches, total)


async def _deliver(alerts: Alerts, user_id: int, claim: _Claim) -> str:
    status, error = "sent", None
    try:
        mail = alerts.template(claim.matches, claim.total, alerts.settings.app_base_url)
        await alerts.mailer.send(
            build_message(alerts.settings, claim.email, mail.subject, mail.text, mail.html)
        )
    except Exception as exc:
        status, error = "failed", describe_failure(exc)
        log.error("digest.failed", "Digest email failed", user_id=user_id, error=error)
    async with alerts.db.session() as s, s.begin():
        await s.execute(
            update(DigestLog).where(DigestLog.id == claim.log_id).values(status=status, error=error)
        )
    return status


async def _record_failure(alerts: Alerts, user_id: int, reason: str) -> None:
    """A `failed` row for a digest that got no row of its own; it moves no window."""
    try:
        now = alerts.clock.now()
        async with alerts.db.session() as s, s.begin():
            await s.execute(
                insert(DigestLog).values(
                    user_id=user_id,
                    status="failed",
                    window_start=now,
                    window_end=now,
                    error=reason,
                    created_at=now,
                )
            )
    except Exception as exc:
        log.error(
            "digest.unlogged",
            "Failed digest not recorded",
            user_id=user_id,
            error=type(exc).__name__,
        )


async def send_digests(
    alerts: Alerts, *, dry_run: bool = False, user_id: int | None = None
) -> DigestSummary:
    """Mail everyone with something new, or `user_id` alone. A dry run sends nothing and moves
    no window."""
    if not dry_run:
        alerts.mailer.ensure_ready()
    enrolled = select(SavedSearch.user_id).where(*ENROLLED).distinct()
    if user_id is not None:
        enrolled = enrolled.where(SavedSearch.user_id == user_id)
    async with alerts.db.read() as s:
        ids = list((await s.scalars(enrolled.order_by(SavedSearch.user_id))).all())
    out = DigestSummary()
    for uid in ids:
        # One person's trouble must not cost the others their mail.
        try:
            claim = await _claim(alerts, uid, dry_run)
        except Exception as exc:
            name = type(exc).__name__  # its words may hold an address
            log.error("digest.failed", "Digest failed", user_id=uid, error=name)
            if not dry_run:
                await _record_failure(alerts, uid, f"matching: {name}")
            claim = "failed"
        if claim is None:
            continue
        try:
            status = claim if isinstance(claim, str) else await _deliver(alerts, uid, claim)
        except Exception as exc:  # the row stays `sending` until it times out
            status = "failed"
            log.error("digest.failed", "Digest failed", user_id=uid, error=type(exc).__name__)
        out.users += 1
        setattr(out, status, getattr(out, status) + 1)
    log.info("digest.done", "Digests processed", **out.__dict__)
    return out


async def send_test_email(mailer: Mailer, settings: AlertSettings, to: str) -> None:
    mailer.ensure_ready()
    message = "Email delivery works."
    await mailer.send(build_message(settings, to, "Test email", message, f"<p>{message}</p>"))


async def digest_status(db: Database) -> list[dict[str, Any]]:
    """Everyone who gets digests, where their last one ended and how their last run went."""
    async with db.read() as s:
        rows = (
            await s.execute(
                select(User.id, User.email, window_end_of(User.id), func.count(SavedSearch.id))
                .join(SavedSearch, SavedSearch.user_id == User.id)
                .where(*ENROLLED)
                .group_by(User.id)
                .order_by(User.id)
            )
        ).all()
        last = {
            r.user_id: r
            for r in await s.execute(
                select(DigestLog.user_id, DigestLog.status, DigestLog.created_at)
                .where(DigestLog.user_id.in_([row[0] for row in rows]))
                .distinct(DigestLog.user_id)
                .order_by(DigestLog.user_id, DigestLog.created_at.desc(), DigestLog.id.desc())
            )
        }
    return [
        {
            "email": email,
            "watermark": watermark,
            "searches": n,
            "last_status": last[uid].status if uid in last else None,
            "last_at": last[uid].created_at if uid in last else None,
        }
        for uid, email, watermark, n in rows
    ]
