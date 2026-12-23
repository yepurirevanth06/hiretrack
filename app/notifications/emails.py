"""Building emails: templates, safe headers and unsubscribe links.

Two injection risks, both from text other users control (a recruiter writes
the job title, a candidate writes their name):

- **HTML injection:** a job titled `<a href="https://evil.example">Click to
  confirm</a>` would become a real link in the candidate's email. The HTML
  templates autoescape every value, so it arrives as harmless text.
- **Header injection:** a name containing "\\r\\nBcc: everyone@..." would add
  headers to the email if pasted into the subject. Line breaks are removed
  from anything that goes into a header.
"""

import base64
import hashlib
import hmac
from dataclasses import dataclass
from email import policy
from email.message import EmailMessage
from email.utils import formatdate
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

from app.core.config import settings

TEMPLATES = Environment(
    loader=FileSystemLoader(Path(__file__).parent / "templates"),
    autoescape=select_autoescape(["html"]),  # .html escaped, .txt left as text
    undefined=StrictUndefined,  # a missing value is a bug, not a blank
    keep_trailing_newline=False,
)


@dataclass(frozen=True)
class RenderedEmail:
    subject: str
    text: str
    html: str


def one_line(value: str, limit: int = 200) -> str:
    """Safe for a header: no line breaks, bounded length."""
    return " ".join(value.split())[:limit]


def render(kind: str, values: dict[str, Any]) -> RenderedEmail:
    subject = TEMPLATES.get_template(f"{kind}.subject.txt").render(values)
    return RenderedEmail(
        subject=one_line(subject),
        text=TEMPLATES.get_template(f"{kind}.txt").render(values),
        html=TEMPLATES.get_template(f"{kind}.html").render(values),
    )


# --- Unsubscribe links -------------------------------------------------------
# The link has to work without signing in (people click it from their inbox),
# so it carries a signature instead: HMAC-SHA256 over the user and kind, keyed
# with a key derived from the app secret. Changing the user id or kind in the
# link breaks the signature, so nobody can unsubscribe someone else.


def _key() -> bytes:
    return hmac.new(
        settings.jwt_secret.encode(), b"unsubscribe-links-v1", hashlib.sha256
    ).digest()


def _sign(user_id: int, kind: str) -> str:
    digest = hmac.new(_key(), f"{user_id}:{kind}".encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest[:18]).decode()


def unsubscribe_token(user_id: int, kind: str) -> str:
    return f"{user_id}.{kind}.{_sign(user_id, kind)}"


def read_unsubscribe_token(token: str) -> tuple[int, str] | None:
    """(user id, kind) if the token is genuine, else None."""
    try:
        user_id, kind, signature = token.split(".")
        uid = int(user_id)
    except ValueError:
        return None
    # compare_digest takes the same time whether the first byte or the last
    # one differs, so the signature can't be guessed byte by byte.
    if not hmac.compare_digest(signature, _sign(uid, kind)):
        return None
    return uid, kind


def unsubscribe_url(user_id: int, kind: str) -> str:
    token = quote(unsubscribe_token(user_id, kind))
    return f"{settings.public_base_url}/notifications/unsubscribe?token={token}"


def build_message(
    *, notification_id: int, to: str, kind: str, user_id: int, values: dict[str, Any]
) -> EmailMessage:
    link = unsubscribe_url(user_id, kind)
    email = render(
        kind, {**values, "base_url": settings.public_base_url, "unsubscribe_url": link}
    )
    # Long headers get folded at 78 characters, and one with no spaces to fold
    # at (a URL) gets RFC 2047-encoded instead: "=?utf-8?q?=3Chttp...", which
    # mail apps don't read as a List-Unsubscribe link. SMTP allows lines up to
    # 998 characters, so fold there. (The end-to-end run against a real SMTP
    # server caught this; the unit tests read headers back through the same
    # library, which decodes them again and hid it.)
    message = EmailMessage(policy=policy.SMTP.clone(max_line_length=998))
    message["From"] = settings.email_from
    message["To"] = one_line(to, 320)
    message["Subject"] = email.subject
    message["Date"] = formatdate(localtime=True)
    # The same Message-ID on every attempt: if a retry sends the email again,
    # many mail systems recognize it as the same message.
    domain = urlparse(settings.public_base_url).hostname or "hiretrack.local"
    message["Message-ID"] = f"<notification-{notification_id}@{domain}>"
    # One-click unsubscribe (RFC 8058), which Gmail and Yahoo require from
    # bulk senders: the mail app shows an "Unsubscribe" button that POSTs here.
    message["List-Unsubscribe"] = f"<{link}>"
    message["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    message.set_content(email.text)
    message.add_alternative(email.html, subtype="html")
    return message
