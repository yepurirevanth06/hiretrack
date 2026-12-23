"""Creating notifications when things happen, and delivering their emails.

Creating happens inside the request's transaction: the notification rows and
the tasks that email them commit together with the change they describe. If
the change rolls back, so do they; if it commits, they can't be lost.

Delivering happens in the worker, and has to live with a hard limit: an email
can't be unsent, and SMTP has no idempotency keys. If a worker sends the email
and crashes before recording that, the retry can't know whether the first
attempt got through. So there are only two honest choices:

- at most once: record "sent" first, then send (a crash loses the email);
- at least once: send first, then record "sent" (a crash duplicates it).

For these notifications a duplicate is better than silence, so it's at least
once, made rarer by recording each attempt ("sending") and reusing the same
Message-ID, and made visible: a retry after an unfinished attempt is logged.
"""

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import Application, EmailOptOut, Notification, User
from app.models.enums import ApplicationStatus, UserRole
from app.models.notification import EmailStatus, NotificationKind
from app.notifications.emails import build_message
from app.notifications.mailer import Mailer
from app.tasks import queue

log = logging.getLogger(__name__)

STATUS_LABELS = {
    ApplicationStatus.APPLIED: "Applied",
    ApplicationStatus.SCREENING: "Screening",
    ApplicationStatus.INTERVIEW: "Interview",
    ApplicationStatus.OFFER: "Offer",
    ApplicationStatus.HIRED: "Hired",
    ApplicationStatus.REJECTED: "Not moving forward",
    ApplicationStatus.WITHDRAWN: "Withdrawn",
}


def opted_out(db: Session, user_id: int, kind: str) -> bool:
    return (
        db.scalar(
            select(EmailOptOut.kind).where(
                EmailOptOut.user_id == user_id, EmailOptOut.kind.in_([kind, "all"])
            )
        )
        is not None
    )


def _facts(application: Application) -> dict[str, Any]:
    job = application.job
    return {
        "application_id": application.id,
        "job_title": job.title,
        "company_name": job.company.name,
        "candidate_name": application.candidate.full_name,
    }


def _create(
    db: Session,
    user: User,
    kind: str,
    dedupe_key: str,
    title: str,
    body: str,
    data: dict,
) -> Notification | None:
    """Add one notification, and queue its email unless the user opted out.
    Returns None if this event was already notified (dedupe_key)."""
    wants_email = settings.email_enabled and not opted_out(db, user.id, kind)
    notification_id = db.execute(
        insert(Notification)
        .values(
            user_id=user.id,
            kind=kind,
            dedupe_key=dedupe_key,
            title=title,
            body=body,
            data=data,
            email_status=EmailStatus.PENDING if wants_email else EmailStatus.SKIPPED,
            email_attempts=0,
        )
        .on_conflict_do_nothing(index_elements=["user_id", "dedupe_key"])
        .returning(Notification.id)
    ).scalar_one_or_none()
    if notification_id is None:
        return None
    if wants_email:
        queue.enqueue(
            db,
            kind="send_email",
            payload={"notification_id": notification_id},
            user_id=user.id,
            idempotency_key=f"notification-{notification_id}-email",
        )
    return db.get(Notification, notification_id)


def application_created(db: Session, application: Application) -> None:
    """Tell every active recruiter of the job's company."""
    facts = _facts(application)
    recruiters = db.scalars(
        select(User).where(
            User.company_id == application.job.company_id,
            User.role == UserRole.RECRUITER,
            User.is_active.is_(True),
        )
    ).all()
    for recruiter in recruiters:
        _create(
            db,
            recruiter,
            NotificationKind.NEW_APPLICANT,
            f"application:{application.id}:created",
            f"New applicant for {facts['job_title']}",
            f"{facts['candidate_name']} applied to {facts['job_title']}.",
            facts,
        )


def status_changed(db: Session, application: Application) -> None:
    """Tell the candidate, unless they made the change themselves (withdrawing)."""
    if application.status == ApplicationStatus.WITHDRAWN:
        return
    candidate = db.scalar(
        select(User).where(User.candidate_id == application.candidate_id)
    )
    if candidate is None:
        return
    label = STATUS_LABELS[application.status]
    facts = {
        **_facts(application),
        "status": application.status.value,
        "status_label": label,
    }
    _create(
        db,
        candidate,
        NotificationKind.STATUS_CHANGED,
        f"application:{application.id}:status:{application.status.value}",
        f"{facts['job_title']}: {label}",
        f"Your application for {facts['job_title']} at {facts['company_name']} moved to {label}.",
        facts,
    )


def applications_rejected(db: Session, application_ids: list[int]) -> None:
    """A closed job rejects its open applications in one UPDATE; tell each
    candidate. The emails are only queued here, so closing a job with 500
    applicants doesn't make the recruiter wait for 500 emails."""
    if not application_ids:
        return
    applications = db.scalars(
        select(Application)
        .where(Application.id.in_(application_ids))
        # The bulk UPDATE bypassed the session, so reload the new status.
        .execution_options(populate_existing=True)
    ).all()
    for application in applications:
        status_changed(db, application)


def deliver_email(db: Session, notification_id: int, mailer: Mailer) -> dict[str, Any]:
    """Send one notification's email (the send_email task). Safe to run again."""
    notification = db.get(Notification, notification_id)
    if notification is None:
        return {"skipped": "notification deleted"}
    if notification.email_status in (
        EmailStatus.SENT,
        EmailStatus.SKIPPED,
        EmailStatus.FAILED,
    ):
        return {"email_status": notification.email_status}  # a replay: nothing to do

    user = db.get(User, notification.user_id)
    # Checked again now, not only when the notification was created: the user
    # may have unsubscribed while the email waited in the queue.
    if user is None or not user.is_active or opted_out(db, user.id, notification.kind):
        notification.email_status = EmailStatus.SKIPPED
        db.commit()
        return {"email_status": EmailStatus.SKIPPED}

    if notification.email_status == EmailStatus.SENDING:
        log.warning(
            "notification %s: an earlier attempt stopped mid-send and may have "
            "delivered it; sending again with the same Message-ID",
            notification.id,
        )
    notification.email_status = EmailStatus.SENDING
    notification.email_attempts += 1
    db.commit()  # record the attempt before the irreversible part

    message = build_message(
        notification_id=notification.id,
        to=user.email,
        kind=notification.kind,
        user_id=user.id,
        values=notification.data,
    )
    mailer.send(message)  # PermanentEmailError and retryable errors propagate

    notification.email_status = EmailStatus.SENT
    notification.email_sent_at = datetime.now(UTC)
    db.commit()
    return {"email_status": EmailStatus.SENT, "attempts": notification.email_attempts}


def mark_failed(db: Session, notification_id: int) -> None:
    notification = db.get(Notification, notification_id)
    if notification is not None:
        notification.email_status = EmailStatus.FAILED
        db.commit()
