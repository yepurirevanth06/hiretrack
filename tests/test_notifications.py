import logging
import smtplib
from collections.abc import Callable
from email.message import EmailMessage
from typing import Any, ClassVar, Self
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import hash_password
from app.models import Candidate, Job, Notification, Task, User
from app.models.enums import UserRole
from app.notifications import service as notifications
from app.notifications.emails import unsubscribe_token
from app.notifications.mailer import PermanentEmailError, SmtpMailer
from tests.conftest import FakeMailer

Run = Callable[[], list[Task]]


@pytest.fixture
def application(
    client: TestClient, candidate: dict, resume: dict, open_job: dict
) -> dict[str, Any]:
    response = client.post(
        f"/jobs/{open_job['id']}/applications",
        json={"resume_id": resume["id"]},
        headers=candidate["headers"],
    )
    assert response.status_code == 201, response.text
    return response.json()


def set_status(client: TestClient, user: dict, application: dict, status: str):
    return client.patch(
        f"/applications/{application['id']}/status",
        json={"status": status},
        headers=user["headers"],
    )


def inbox(db: Session, user_id: int) -> list[Notification]:
    return list(
        db.scalars(
            select(Notification)
            .where(Notification.user_id == user_id)
            .order_by(Notification.id)
        ).all()
    )


def email_tasks(db: Session) -> int:
    return (
        db.scalar(
            select(func.count()).select_from(Task).where(Task.kind == "send_email")
        )
        or 0
    )


def html_part(message: EmailMessage) -> str:
    part = message.get_body(("html",))
    assert part is not None
    return part.get_content()


def text_part(message: EmailMessage) -> str:
    part = message.get_body(("plain",))
    assert part is not None
    return part.get_content()


def token_from(message: EmailMessage) -> str:
    link = message["List-Unsubscribe"].strip("<>")
    return parse_qs(urlparse(link).query)["token"][0]


# --- Who gets told what ----------------------------------------------------


def test_applying_notifies_the_jobs_recruiters_by_email(
    db: Session,
    application: dict,
    recruiter: dict,
    candidate: dict,
    run_tasks: Run,
    mailbox: FakeMailer,
) -> None:
    [notification] = inbox(db, recruiter["id"])
    assert notification.kind == "new_applicant"
    assert notification.email_status == "pending"
    assert inbox(db, candidate["id"]) == []

    run_tasks()

    [message] = mailbox.sent
    assert message["To"] == recruiter["email"]
    assert message["Subject"] == "New applicant for Backend Engineer: Candidate x"
    assert message["Message-ID"] == f"<notification-{notification.id}@localhost>"
    assert "Candidate x" in text_part(message)
    assert f"/applications/{application['id']}" in html_part(message)
    db.refresh(notification)
    assert (notification.email_status, notification.email_attempts) == ("sent", 1)


def test_every_active_recruiter_of_the_company_is_told(
    db: Session,
    client: TestClient,
    recruiter: dict,
    candidate: dict,
    resume: dict,
    open_job: dict,
) -> None:
    colleague = User(
        email="colleague@acme-corp.com",
        password_hash=hash_password("x"),
        role=UserRole.RECRUITER,
        company_id=recruiter["company_id"],
    )
    gone = User(
        email="left@acme-corp.com",
        password_hash=hash_password("x"),
        role=UserRole.RECRUITER,
        company_id=recruiter["company_id"],
        is_active=False,
    )
    db.add_all([colleague, gone])
    db.commit()

    client.post(
        f"/jobs/{open_job['id']}/applications",
        json={"resume_id": resume["id"]},
        headers=candidate["headers"],
    )

    assert len(inbox(db, recruiter["id"])) == 1
    assert len(inbox(db, colleague.id)) == 1
    assert inbox(db, gone.id) == []


def test_status_changes_are_emailed_to_the_candidate(
    db: Session,
    client: TestClient,
    application: dict,
    recruiter: dict,
    candidate: dict,
    run_tasks: Run,
    mailbox: FakeMailer,
) -> None:
    set_status(client, recruiter, application, "screening")
    set_status(client, recruiter, application, "rejected")

    titles = [n.title for n in inbox(db, candidate["id"])]
    assert titles == [
        "Backend Engineer: Screening",
        "Backend Engineer: Not moving forward",
    ]

    run_tasks()
    subjects = sorted(
        m["Subject"] for m in mailbox.sent if m["To"] == candidate["email"]
    )
    assert subjects == [
        "Your application for Backend Engineer at Acme Corp: Not moving forward",
        "Your application for Backend Engineer at Acme Corp: Screening",
    ]


def test_withdrawing_tells_nobody(
    db: Session, client: TestClient, application: dict, candidate: dict, recruiter: dict
) -> None:
    set_status(client, candidate, application, "withdrawn")

    assert inbox(db, candidate["id"]) == []
    assert len(inbox(db, recruiter["id"])) == 1  # only the original new-applicant one


def test_the_same_event_is_notified_once(
    db: Session, application: dict, candidate: dict
) -> None:
    from app.models import Application

    app_row = db.get(Application, application["id"])
    assert app_row is not None
    notifications.status_changed(db, app_row)
    notifications.status_changed(db, app_row)  # a replayed request, say
    db.commit()

    assert len(inbox(db, candidate["id"])) == 1


def test_a_rolled_back_change_leaves_no_notification(
    db: Session, application: dict, candidate: dict
) -> None:
    from app.models import Application

    app_row = db.get(Application, application["id"])
    assert app_row is not None
    before = email_tasks(db)
    notifications.status_changed(db, app_row)
    db.rollback()  # the status change failed later in the same transaction

    assert inbox(db, candidate["id"]) == []
    assert email_tasks(db) == before


def test_closing_a_job_queues_an_email_per_rejected_candidate(
    db: Session,
    client: TestClient,
    application: dict,
    recruiter: dict,
    candidate: dict,
    open_job: dict,
) -> None:
    before = email_tasks(db)

    client.post(f"/jobs/{open_job['id']}/close", headers=recruiter["headers"])

    [notification] = inbox(db, candidate["id"])
    assert notification.data["status"] == "rejected"
    assert email_tasks(db) == before + 1  # queued, not sent during the request


# --- Preferences and unsubscribing ------------------------------------------


def test_opted_out_kinds_still_reach_the_inbox_but_not_email(
    db: Session, client: TestClient, application: dict, recruiter: dict, candidate: dict
) -> None:
    response = client.put(
        "/me/notification-preferences",
        json={"status_changed": False, "new_applicant": True},
        headers=candidate["headers"],
    )
    assert response.json() == {"status_changed": False, "new_applicant": True}
    before = email_tasks(db)

    set_status(client, recruiter, application, "screening")

    [notification] = inbox(db, candidate["id"])
    assert notification.email_status == "skipped"
    assert email_tasks(db) == before


def test_unsubscribing_while_an_email_is_queued_stops_it(
    db: Session,
    client: TestClient,
    application: dict,
    recruiter: dict,
    run_tasks: Run,
    mailbox: FakeMailer,
) -> None:
    token = unsubscribe_token(recruiter["id"], "new_applicant")

    assert client.post(f"/notifications/unsubscribe?token={token}").status_code == 200
    run_tasks()

    assert mailbox.sent == []
    [notification] = inbox(db, recruiter["id"])
    assert notification.email_status == "skipped"


def test_the_unsubscribe_link_shows_a_button_and_changes_nothing(
    client: TestClient, candidate: dict
) -> None:
    """Mail security scanners open every link in an email. If GET unsubscribed,
    they'd unsubscribe people who never clicked."""
    token = unsubscribe_token(candidate["id"], "status_changed")

    page = client.get(f"/notifications/unsubscribe?token={token}")

    assert page.status_code == 200
    assert '<form method="post"' in page.text
    prefs = client.get("/me/notification-preferences", headers=candidate["headers"])
    assert prefs.json()["status_changed"] is True


def test_one_click_unsubscribe_works_without_signing_in_and_can_repeat(
    client: TestClient, candidate: dict
) -> None:
    token = unsubscribe_token(candidate["id"], "status_changed")
    # What a mail app's Unsubscribe button sends (RFC 8058).
    for _ in range(2):
        response = client.post(
            f"/notifications/unsubscribe?token={token}",
            data={"List-Unsubscribe": "One-Click"},
        )
        assert response.status_code == 200

    prefs = client.get(
        "/me/notification-preferences", headers=candidate["headers"]
    ).json()
    assert prefs == {"status_changed": False, "new_applicant": True}


def test_an_all_token_unsubscribes_from_everything(
    client: TestClient, candidate: dict
) -> None:
    client.post(
        f"/notifications/unsubscribe?token={unsubscribe_token(candidate['id'], 'all')}"
    )
    prefs = client.get(
        "/me/notification-preferences", headers=candidate["headers"]
    ).json()
    assert prefs == {"status_changed": False, "new_applicant": False}

    client.put(
        "/me/notification-preferences",
        json={"status_changed": True, "new_applicant": True},
        headers=candidate["headers"],
    )
    prefs = client.get(
        "/me/notification-preferences", headers=candidate["headers"]
    ).json()
    assert prefs == {"status_changed": True, "new_applicant": True}


@pytest.mark.parametrize("method", ["get", "post"])
def test_forged_unsubscribe_links_are_refused(
    client: TestClient, candidate: dict, make_candidate: Callable, method: str
) -> None:
    victim = make_candidate("victim")
    mine = unsubscribe_token(candidate["id"], "status_changed")
    _, kind, signature = mine.split(".")
    forged = f"{victim['id']}.{kind}.{signature}"  # my signature, their id

    for token in (forged, "garbage", f"{candidate['id']}.bogus.{signature}"):
        response = getattr(client, method)(f"/notifications/unsubscribe?token={token}")
        assert response.status_code == 400

    prefs = client.get("/me/notification-preferences", headers=victim["headers"]).json()
    assert prefs["status_changed"] is True


def test_signed_tokens_for_unknown_kinds_are_refused(
    client: TestClient, candidate: dict
) -> None:
    token = unsubscribe_token(candidate["id"], "marketing")
    assert client.post(f"/notifications/unsubscribe?token={token}").status_code == 400


def test_emails_carry_one_click_unsubscribe_headers(
    client: TestClient,
    application: dict,
    recruiter: dict,
    run_tasks: Run,
    mailbox: FakeMailer,
) -> None:
    run_tasks()
    [message] = mailbox.sent

    assert message["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    token = token_from(message)
    assert client.post(f"/notifications/unsubscribe?token={token}").status_code == 200
    prefs = client.get(
        "/me/notification-preferences", headers=recruiter["headers"]
    ).json()
    assert prefs["new_applicant"] is False


def test_the_unsubscribe_header_goes_out_unencoded(
    application: dict, run_tasks: Run, mailbox: FakeMailer
) -> None:
    """Checked on the bytes sent over SMTP, not through the email library,
    which would decode an RFC 2047-encoded header and hide the problem."""
    run_tasks()
    [message] = mailbox.sent

    raw = message.as_bytes()
    line = next(
        line for line in raw.split(b"\r\n") if line.startswith(b"List-Unsubscribe:")
    )
    assert line.startswith(b"List-Unsubscribe: <http://localhost:8000/notifications/")
    assert b"=?utf-8?" not in line


# --- Injection through other people's text ----------------------------------


def test_html_in_a_job_title_is_escaped_in_the_email(
    db: Session,
    client: TestClient,
    application: dict,
    recruiter: dict,
    open_job: dict,
    run_tasks: Run,
    mailbox: FakeMailer,
) -> None:
    db.execute(
        update(Job)
        .where(Job.id == open_job["id"])
        .values(title='<a href="https://evil.example">Confirm your account</a>')
    )
    db.commit()

    set_status(client, recruiter, application, "screening")
    run_tasks()

    [message] = [m for m in mailbox.sent if "evil" in str(m["Subject"])]
    html = html_part(message)
    assert '<a href="https://evil.example">' not in html
    assert "&lt;a href=&#34;https://evil.example&#34;&gt;" in html


def test_line_breaks_in_names_cannot_add_email_headers(
    db: Session,
    client: TestClient,
    candidate: dict,
    resume: dict,
    open_job: dict,
    run_tasks: Run,
    mailbox: FakeMailer,
) -> None:
    db.execute(
        update(Candidate)
        .where(Candidate.id == candidate["candidate_id"])
        .values(full_name="Eve\r\nBcc: everyone@example.com")
    )
    db.commit()
    client.post(
        f"/jobs/{open_job['id']}/applications",
        json={"resume_id": resume["id"]},
        headers=candidate["headers"],
    )

    run_tasks()

    [message] = mailbox.sent
    assert message["Bcc"] is None
    assert (
        message["Subject"]
        == "New applicant for Backend Engineer: Eve Bcc: everyone@example.com"
    )


# --- Delivery: retries, crashes and replays ----------------------------------


class FlakyMailer(FakeMailer):
    def __init__(self, failures: list[Exception]) -> None:
        super().__init__()
        self.failures = failures
        self.message_ids: list[str] = []

    def send(self, message: EmailMessage) -> None:
        self.message_ids.append(message["Message-ID"])
        if self.failures:
            raise self.failures.pop(0)
        super().send(message)


def make_due(db: Session) -> None:
    db.execute(
        update(Task).values(run_at=func.now() - func.make_interval(0, 0, 0, 0, 0, 0, 1))
    )
    db.commit()


def test_a_temporary_mail_outage_is_retried_with_the_same_message_id(
    db: Session,
    application: dict,
    recruiter: dict,
    run_tasks: Run,
    mailbox: FakeMailer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    flaky = FlakyMailer([ConnectionRefusedError("mail server down")])
    monkeypatch.setattr(mailbox, "send", flaky.send)

    [task] = run_tasks()
    assert (task.status, task.attempts) == ("queued", 1)
    make_due(db)
    [task] = run_tasks()

    assert task.status == "succeeded"
    assert len(flaky.sent) == 1
    assert flaky.message_ids[0] == flaky.message_ids[1]
    [notification] = inbox(db, recruiter["id"])
    assert (notification.email_status, notification.email_attempts) == ("sent", 2)


def test_a_bad_address_fails_for_good_without_retrying(
    db: Session,
    application: dict,
    recruiter: dict,
    run_tasks: Run,
    mailbox: FakeMailer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    flaky = FlakyMailer([PermanentEmailError("550 no such user")])
    monkeypatch.setattr(mailbox, "send", flaky.send)

    [task] = run_tasks()

    assert (task.status, task.attempts) == ("dead", 1)
    [notification] = inbox(db, recruiter["id"])
    assert notification.email_status == "failed"


def test_a_crash_mid_send_is_resent_and_logged(
    db: Session,
    application: dict,
    recruiter: dict,
    run_tasks: Run,
    mailbox: FakeMailer,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """At least once: a worker that died between sending and recording it
    leaves "sending" behind. The retry can't know if the email got out, so it
    sends again (same Message-ID) and says so in the log."""
    db.execute(update(Notification).values(email_status="sending", email_attempts=1))
    db.commit()

    with caplog.at_level(logging.WARNING):
        run_tasks()

    assert len(mailbox.sent) == 1
    assert "may have delivered it" in caplog.text
    [notification] = inbox(db, recruiter["id"])
    assert (notification.email_status, notification.email_attempts) == ("sent", 2)


def test_replaying_a_sent_notification_sends_nothing(
    db: Session, application: dict, recruiter: dict, run_tasks: Run, mailbox: FakeMailer
) -> None:
    run_tasks()
    [notification] = inbox(db, recruiter["id"])

    result = notifications.deliver_email(db, notification.id, mailbox)

    assert result == {"email_status": "sent"}
    assert len(mailbox.sent) == 1


def test_deactivated_users_are_not_emailed(
    db: Session, application: dict, recruiter: dict, run_tasks: Run, mailbox: FakeMailer
) -> None:
    db.execute(update(User).where(User.id == recruiter["id"]).values(is_active=False))
    db.commit()

    run_tasks()

    assert mailbox.sent == []
    assert inbox(db, recruiter["id"])[0].email_status == "skipped"


def test_deleted_notifications_are_skipped(db: Session, mailbox: FakeMailer) -> None:
    assert notifications.deliver_email(db, 999_999, mailbox) == {
        "skipped": "notification deleted"
    }


def test_with_email_turned_off_only_the_inbox_is_used(
    db: Session,
    client: TestClient,
    recruiter: dict,
    candidate: dict,
    resume: dict,
    open_job: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "email_enabled", False)
    client.post(
        f"/jobs/{open_job['id']}/applications",
        json={"resume_id": resume["id"]},
        headers=candidate["headers"],
    )

    assert inbox(db, recruiter["id"])[0].email_status == "skipped"
    assert email_tasks(db) == 0


# --- The in-app inbox --------------------------------------------------------


def test_the_inbox_lists_newest_first_and_tracks_reading(
    client: TestClient, application: dict, recruiter: dict, candidate: dict
) -> None:
    set_status(client, recruiter, application, "screening")
    set_status(client, recruiter, application, "interview")
    headers = candidate["headers"]

    items = client.get("/me/notifications", headers=headers).json()
    assert [n["title"] for n in items] == [
        "Backend Engineer: Interview",
        "Backend Engineer: Screening",
    ]

    read = client.post(f"/me/notifications/{items[1]['id']}/read", headers=headers)
    assert read.json()["read_at"] is not None
    again = client.post(f"/me/notifications/{items[1]['id']}/read", headers=headers)
    assert again.json()["read_at"] == read.json()["read_at"]
    unread = client.get("/me/notifications?unread_only=true", headers=headers).json()
    assert [n["id"] for n in unread] == [items[0]["id"]]


def test_other_peoples_notifications_look_missing(
    client: TestClient, db: Session, application: dict, recruiter: dict, candidate: dict
) -> None:
    [theirs] = inbox(db, recruiter["id"])
    response = client.post(
        f"/me/notifications/{theirs.id}/read", headers=candidate["headers"]
    )
    assert response.status_code == 404


# --- SMTP error handling -----------------------------------------------------


class FakeSMTP:
    """Stands in for smtplib.SMTP; records what the mailer did."""

    error: ClassVar[Exception | None] = None
    sent: ClassVar[list[Any]] = []

    def __init__(self, host: str, port: int, timeout: float) -> None:
        pass

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def starttls(self) -> None:
        FakeSMTP.sent.append("starttls")

    def login(self, user: str, password: str) -> None:
        FakeSMTP.sent.append("login")

    def send_message(self, message: EmailMessage) -> None:
        if FakeSMTP.error is not None:
            raise FakeSMTP.error
        FakeSMTP.sent.append(message)


@pytest.mark.parametrize(
    ("error", "permanent"),
    [
        (
            smtplib.SMTPRecipientsRefused({"x@example.com": (550, b"no such user")}),
            True,
        ),
        (smtplib.SMTPDataError(554, b"rejected as spam"), True),
        (smtplib.SMTPDataError(451, b"try again later"), False),
        (smtplib.SMTPServerDisconnected("gone"), False),
    ],
)
def test_smtp_errors_are_sorted_into_permanent_and_temporary(
    monkeypatch: pytest.MonkeyPatch, error: Exception, permanent: bool
) -> None:
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    FakeSMTP.error = error
    try:
        expected = PermanentEmailError if permanent else type(error)
        with pytest.raises(expected):
            SmtpMailer().send(EmailMessage())
    finally:
        FakeSMTP.error = None


def test_real_providers_get_tls_and_a_login(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(settings, "smtp_starttls", True)
    monkeypatch.setattr(settings, "smtp_username", "apikey")
    monkeypatch.setattr(settings, "smtp_password", "secret")
    FakeSMTP.sent = []

    SmtpMailer().send(EmailMessage())

    assert FakeSMTP.sent[:2] == ["starttls", "login"]
