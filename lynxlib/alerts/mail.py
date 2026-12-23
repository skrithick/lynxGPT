"""Mailers: SMTP, gated by `EMAIL_ENABLED`, and an in-memory fake."""

from __future__ import annotations

import asyncio
import re
import smtplib
import ssl
from email.message import EmailMessage
from typing import Protocol

from lynxlib.alerts.settings import AlertSettings
from lynxlib.core.errors import ExitCode, LynxError, ValidationFailed
from lynxlib.documents.text import storable

TIMEOUT_S = 30  # for each step of talking to the mail server
MAX_SUBJECT_CHARS = 200
# One plain address: nothing that a header reads as a second one, a name or an encoded word.
_ADDRESS = re.compile(r'[^@\s,;:<>()\[\]\\"]+@[^@\s,;:<>()\[\]\\"]+')
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class EmailDisabledError(LynxError):
    exit_code = ExitCode.DISABLED
    code = "email_disabled"
    http_status = 503


class Mailer(Protocol):
    def ensure_ready(self) -> None: ...

    async def send(self, msg: EmailMessage) -> None: ...


def build_message(
    settings: AlertSettings, to: str, subject: str, text: str, html: str
) -> EmailMessage:
    if not _ADDRESS.fullmatch(to) or _CONTROL.search(to) or "=?" in to or storable(to) != to:
        raise ValidationFailed("not a mail address")
    msg = EmailMessage()
    msg["From"] = settings.smtp_from
    msg["To"] = to
    # A subject may quote a record: it stays on one line, and an encoded word, which could stand
    # for a line break, stays as written.
    line = " ".join(_CONTROL.sub(" ", storable(subject)).split()).replace("=?", "= ?")
    msg["Subject"] = line[:MAX_SUBJECT_CHARS]
    msg.set_content(storable(text))
    msg.add_alternative(storable(html), subtype="html")
    return msg


def describe_failure(exc: Exception) -> str:
    """Why a mail failed, fit to be stored: a server's words may repeat an address or a
    password, and so may any error that did not come from the connection."""
    name = type(exc).__name__
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        codes = sorted({code for code, _ in exc.recipients.values()})
        return f"{name}: {', '.join(map(str, codes))}"
    if isinstance(exc, smtplib.SMTPResponseException):
        return f"{name}: {exc.smtp_code}"
    if isinstance(exc, OSError) and not isinstance(exc, smtplib.SMTPException):
        return f"{name}: {exc}"[:300]
    return name


class SmtpMailer:
    def __init__(self, settings: AlertSettings) -> None:
        self.settings = settings

    def ensure_ready(self) -> None:
        if not self.settings.email_enabled:
            raise EmailDisabledError("Email is disabled (set EMAIL_ENABLED=true to send)")
        if not self.settings.smtp_host:
            raise EmailDisabledError("SMTP_HOST is not configured", code="email_unconfigured")

    async def send(self, msg: EmailMessage) -> None:
        self.ensure_ready()
        await asyncio.to_thread(self._send_sync, msg)

    def _send_sync(self, msg: EmailMessage) -> None:
        s = self.settings
        accepted = False
        try:
            with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=TIMEOUT_S) as smtp:
                if s.smtp_starttls:
                    smtp.starttls(context=ssl.create_default_context())
                if s.smtp_user:
                    smtp.login(s.smtp_user, s.smtp_password.get_secret_value())
                smtp.send_message(msg)
                accepted = True
        except OSError:  # SMTP errors are among them
            if not accepted:  # a bad goodbye after that would only get the mail sent again
                raise


class FakeMailer:
    """Records messages; `fail_with` makes sends raise (a simulated mail server failure)."""

    def __init__(self, enabled: bool = True) -> None:
        self.sent: list[EmailMessage] = []
        self.enabled = enabled
        self.fail_with: Exception | None = None

    def ensure_ready(self) -> None:
        if not self.enabled:
            raise EmailDisabledError("Email is disabled (set EMAIL_ENABLED=true to send)")

    async def send(self, msg: EmailMessage) -> None:
        self.ensure_ready()
        if self.fail_with is not None:
            raise self.fail_with
        self.sent.append(msg)
