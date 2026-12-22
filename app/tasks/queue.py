"""A job queue in Postgres.

Why not Redis or RabbitMQ? Enqueueing here is an INSERT in the same database
transaction as the rest of the request. A separate broker means two writes
that can disagree: commit the database and crash before publishing, and the
work is lost; publish and then roll back, and a worker processes data that
doesn't exist. One transaction can't half-happen. The cost is throughput: a
Postgres queue comfortably handles hundreds of tasks a second, not the tens of
thousands a dedicated broker does, which is far more than resume parsing needs.

The guarantees, and how they're kept:

- **Each task is claimed by one worker at a time.** `FOR UPDATE SKIP LOCKED`
  locks the row it picks and makes other workers skip it instead of waiting,
  so ten workers take ten different tasks without blocking each other.
- **A crashed worker doesn't lose its task.** Claiming grants a lease
  (`locked_until`). If the worker dies, the lease runs out and the task is
  claimed again. So delivery is *at least once*, and handlers must be safe to
  run twice (idempotent).
- **Failures are retried with exponential backoff and jitter**, so a provider
  outage isn't hammered and retries from many tasks don't arrive in lockstep.
- **Poison tasks stop.** `attempts` counts every claim, including ones whose
  worker crashed mid-task, so a task that kills its worker every time ends in
  the dead-letter state after `max_attempts` instead of looping forever.
"""

import logging
import random
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.task import Task, TaskStatus

log = logging.getLogger(__name__)


def enqueue(
    db: Session,
    *,
    kind: str,
    payload: dict[str, Any],
    user_id: int,
    idempotency_key: str | None = None,
) -> tuple[Task, bool]:
    """Add a task (committed with the caller's transaction). Returns the task
    and whether it's new. With an idempotency key, a retried request (the
    client timed out, the network dropped the response) gets the first task
    back instead of paying for the work twice."""
    values = {
        "kind": kind,
        "payload": payload,
        "user_id": user_id,
        "idempotency_key": idempotency_key,
        "max_attempts": settings.task_max_attempts,
        "status": TaskStatus.QUEUED,
        "attempts": 0,
    }
    if idempotency_key is None:
        task = Task(**values)
        db.add(task)
        db.flush()
        return task, True
    # INSERT ... ON CONFLICT DO NOTHING: safe even if two copies of the same
    # request arrive at the same moment, which "SELECT, then INSERT" isn't.
    inserted = db.execute(
        insert(Task)
        .values(**values)
        .on_conflict_do_nothing(index_elements=["user_id", "idempotency_key"])
        .returning(Task.id)
    ).scalar_one_or_none()
    task_id = (
        inserted
        or db.scalars(
            select(Task.id).where(
                Task.user_id == user_id, Task.idempotency_key == idempotency_key
            )
        ).one()
    )
    return db.get_one(Task, task_id), inserted is not None


def claim(db: Session, worker_id: str) -> Task | None:
    """Take the oldest task that's due, or whose worker's lease has run out.
    Commits right away, so the row lock is held only for this instant; from
    then on the lease, not a lock, says who owns the task."""
    # A task whose worker died on its last allowed attempt is never retried:
    # something about it may be killing workers (a poison message).
    db.execute(
        update(Task)
        .where(
            Task.status == TaskStatus.RUNNING,
            Task.locked_until < func.now(),
            Task.attempts >= Task.max_attempts,
        )
        .values(
            status=TaskStatus.DEAD,
            locked_until=None,
            finished_at=func.now(),
            last_error="the worker stopped responding on every attempt",
        )
    )
    due = (
        select(Task.id)
        .where(
            Task.run_at <= func.now(),
            (Task.status == TaskStatus.QUEUED)
            | ((Task.status == TaskStatus.RUNNING) & (Task.locked_until < func.now())),
        )
        .order_by(Task.run_at)
        .limit(1)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    task_id = db.execute(
        update(Task)
        .where(Task.id == due)
        .values(
            status=TaskStatus.RUNNING,
            attempts=Task.attempts + 1,
            locked_by=worker_id,
            locked_until=func.now() + timedelta(seconds=settings.task_lease_seconds),
        )
        .returning(Task.id)
    ).scalar_one_or_none()
    db.commit()
    if task_id is None:
        return None
    task = db.get_one(Task, task_id)
    db.refresh(task)
    return task


def _still_ours(db: Session, task: Task, worker_id: str) -> bool:
    """A worker that was too slow may have lost its lease to another worker.
    Then the other worker owns the outcome, and this one must not overwrite it."""
    db.refresh(task)
    return task.status == TaskStatus.RUNNING and task.locked_by == worker_id


def complete(db: Session, task: Task, worker_id: str, result: dict[str, Any]) -> None:
    if not _still_ours(db, task, worker_id):
        log.warning(
            "task %s finished after its lease was lost; result discarded", task.id
        )
        db.rollback()
        return
    task.status = TaskStatus.SUCCEEDED
    task.result = result
    task.last_error = None
    task.locked_until = None
    task.finished_at = func.now()
    task.payload = _without_personal_data(task.payload)
    db.commit()


def backoff_seconds(attempts: int) -> float:
    """Exponential backoff with full jitter: a random wait between 0 and
    base x 2^(attempts-1), capped. Without the randomness, every task that
    failed during an outage would retry at the same instant when it ends."""
    ceiling = min(
        settings.task_backoff_max_seconds,
        settings.task_backoff_base_seconds * 2 ** (attempts - 1),
    )
    return random.uniform(0, ceiling)


def fail(
    db: Session, task: Task, worker_id: str, error: str, *, retryable: bool
) -> None:
    if not _still_ours(db, task, worker_id):
        db.rollback()
        return
    task.last_error = error[:2000]
    task.locked_until = None
    if retryable and task.attempts < task.max_attempts:
        task.status = TaskStatus.QUEUED
        # Postgres's clock, like claim(): app servers' clocks can drift apart.
        task.run_at = func.now() + timedelta(seconds=backoff_seconds(task.attempts))
        log.warning(
            "task %s attempt %s failed, retrying: %s", task.id, task.attempts, error
        )
    else:
        # The input is kept so the task can be retried once the cause is
        # fixed (python -m app.worker retry-dead).
        task.status = TaskStatus.DEAD
        task.finished_at = func.now()
        log.error(
            "task %s is dead after %s attempts: %s", task.id, task.attempts, error
        )
    db.commit()


def retry_dead(db: Session) -> int:
    """Put dead tasks back in the queue with a fresh set of attempts, after
    whatever killed them has been fixed (the dead-letter queue's redrive)."""
    result = db.execute(
        update(Task)
        .where(Task.status == TaskStatus.DEAD)
        .values(
            status=TaskStatus.QUEUED,
            attempts=0,
            run_at=func.now(),
            finished_at=None,
            last_error=None,
        )
    )
    db.commit()
    return result.rowcount


def stats(db: Session) -> dict[str, int]:
    rows = db.execute(select(Task.status, func.count()).group_by(Task.status)).all()
    return {status: count for status, count in rows}


def _without_personal_data(payload: dict[str, Any]) -> dict[str, Any]:
    """Resume text is personal data. Once the work succeeded it has no reason
    to sit in the tasks table, so only the references are kept."""
    return {key: value for key, value in payload.items() if key != "text"}
