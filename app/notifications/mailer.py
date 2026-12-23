"""Sending email over SMTP, and telling temporary failures from permanent ones."""

import smtplib
from email.message import EmailMessage
from typing import Protocol

from app.core.config import settings


class PermanentEmailError(Exception):
    """The mail server refused this message for good (unknown address, policy
    rejection). Retrying would get the same answer."""


class Mailer(Protocol):
    def send(self, message: EmailMessage) -> None: ...


class SmtpMailer:
    def send(self, message: EmailMessage) -> None:
        try:
            with smtplib.SMTP(
                settings.smtp_host, settings.smtp_port, timeout=10
            ) as smtp:
                if settings.smtp_starttls:
                    smtp.starttls()
                if settings.smtp_username and settings.smtp_password:
                    smtp.login(settings.smtp_username, settings.smtp_password)
                smtp.send_message(message)
        except smtplib.SMTPRecipientsRefused as exc:
            raise PermanentEmailError(f"recipient refused: {exc.recipients}") from exc
        except smtplib.SMTPResponseException as exc:
            # SMTP codes say it themselves: 4xx means try later, 5xx means no.
            if 500 <= exc.smtp_code < 600:
                raise PermanentEmailError(
                    f"{exc.smtp_code} {exc.smtp_error!r}"
                ) from exc
            raise
        # Anything else (connection refused, timeouts, disconnects) is raised
        # as is, and the task queue retries it with backoff.


def get_mailer() -> Mailer:
    return SmtpMailer()
