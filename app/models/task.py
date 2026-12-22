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
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin


class TaskStatus:
    QUEUED = "queued"  # waiting, or waiting to be retried at run_at
    RUNNING = "running"  # claimed by a worker until locked_until
    SUCCEEDED = "succeeded"
    DEAD = "dead"  # out of attempts, or failed in a way retrying can't fix


class Task(TimestampMixin, Base):
    """A unit of background work, stored in Postgres.

    Called a task, not a job, because "jobs" are the job postings. Postgres is
    the queue: enqueueing is an INSERT in the same transaction as everything
    else, so a task can't be lost or sent for data that was rolled back, and
    workers claim tasks with FOR UPDATE SKIP LOCKED (see app/tasks/queue.py).
    """

    __tablename__ = "tasks"
    __table_args__ = (
        # The same Idempotency-Key from the same user returns the first task.
        UniqueConstraint("user_id", "idempotency_key"),
        # What workers scan: only unfinished tasks, oldest due first. Finished
        # tasks pile up over time but never slow this index down.
        Index(
            "ix_tasks_due",
            "run_at",
            postgresql_where=text("status IN ('queued', 'running')"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    kind: Mapped[str] = mapped_column(String(50))
    status: Mapped[str] = mapped_column(String(20), default=TaskStatus.QUEUED)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(100))

    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer)
    # When the task may run next: now, or later after a failure (backoff).
    run_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    # The lease: a running task belongs to locked_by until locked_until. If
    # that worker dies, the lease runs out and another worker takes over.
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    locked_by: Mapped[str | None] = mapped_column(String(100))
    last_error: Mapped[str | None] = mapped_column(Text)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
