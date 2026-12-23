from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class NotificationKind:
    NEW_APPLICANT = "new_applicant"  # to the job's recruiters
    STATUS_CHANGED = "status_changed"  # to the candidate
    ALL = (NEW_APPLICANT, STATUS_CHANGED)


class EmailStatus:
    PENDING = "pending"  # queued for sending
    SENDING = "sending"  # a worker started sending (see app/notifications/delivery.py)
    SENT = "sent"
    SKIPPED = "skipped"  # the user opted out, or was deactivated
    FAILED = "failed"  # the mail server refused it for good (bad address)


class Notification(Base):
    """Something a user should know about: shown in their in-app inbox, and
    emailed unless they've opted out of that kind."""

    __tablename__ = "notifications"
    __table_args__ = (
        # One notification per event per user, however many times the code
        # that reports the event runs (a retried request, a replayed task).
        UniqueConstraint("user_id", "dedupe_key"),
        Index("ix_notifications_inbox", "user_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(50))
    dedupe_key: Mapped[str] = mapped_column(String(200))
    title: Mapped[str] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text)
    # The facts at the time of the event (names, job title, new status), so the
    # email says what was true then, even if the job is renamed later.
    data: Mapped[dict[str, Any]] = mapped_column(JSONB)
    email_status: Mapped[str] = mapped_column(String(20))
    email_attempts: Mapped[int] = mapped_column(Integer, default=0)
    email_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class EmailOptOut(Base):
    """A kind of email a user doesn't want ("all" for every kind)."""

    __tablename__ = "email_opt_outs"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    kind: Mapped[str] = mapped_column(String(50), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
