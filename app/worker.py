"""The background worker: claims tasks from Postgres and runs them.

    uv run python -m app.worker              # run until Ctrl+C / SIGTERM
    uv run python -m app.worker stats        # how many tasks in each state
    uv run python -m app.worker retry-dead   # requeue dead tasks after a fix
    uv run python -m app.worker cleanup-uploads  # uploads started a day ago, never completed

Run as many as you like (on one machine or many): SKIP LOCKED gives each one
different tasks. Stopping is graceful: a worker finishes the task in hand,
then exits. If it's killed outright, its lease runs out and another worker
picks the task up.
"""

import argparse
import logging
import os
import random
import signal
import socket
import threading
from types import FrameType

from sqlalchemy.orm import Session

from app.ai.embeddings import get_embedder
from app.ai.llm import get_llm
from app.core.config import settings
from app.db.session import SessionLocal
from app.db.tenant import BYPASS_KEY, TENANT_KEY
from app.models.task import Task
from app.notifications.mailer import get_mailer
from app.services.resume_upload_service import ResumeUploadService
from app.storage import get_storage
from app.tasks import queue
from app.tasks.handlers import HANDLERS, PermanentTaskError, TaskDeps

log = logging.getLogger("app.worker")


def process_next(db: Session, worker_id: str, deps: TaskDeps) -> Task | None:
    """Claim one due task and run it. Returns the task, or None if the queue
    had nothing due. Never raises for a failing task: failures are recorded
    on the task and retried or dead-lettered."""
    task = queue.claim(db, worker_id)
    if task is None:
        return None
    log.info(
        "task %s (%s) attempt %s/%s",
        task.id,
        task.kind,
        task.attempts,
        task.max_attempts,
    )
    try:
        handler = HANDLERS.get(task.kind)
        if handler is None:
            raise PermanentTaskError(f"no handler for task kind {task.kind!r}")
        result = handler(db, task, deps)
    except PermanentTaskError as exc:
        db.rollback()
        queue.fail(db, task, worker_id, str(exc), retryable=False)
    except Exception as exc:  # anything else might work next time
        log.warning("task %s raised", task.id, exc_info=True)  # keep the traceback
        db.rollback()
        queue.fail(db, task, worker_id, f"{type(exc).__name__}: {exc}", retryable=True)
    else:
        queue.complete(db, task, worker_id, result)
    finally:
        db.info.pop(TENANT_KEY, None)  # the next task is someone else's
    return task


class Worker:
    def __init__(self, deps: TaskDeps | None = None) -> None:
        self.deps = deps or TaskDeps(
            llm=get_llm, embedder=get_embedder, storage=get_storage, mailer=get_mailer
        )
        self.id = f"{socket.gethostname()}:{os.getpid()}"
        self.stopping = threading.Event()

    def stop(self, signum: int | None = None, frame: FrameType | None = None) -> None:
        if not self.stopping.is_set():
            log.info("stopping after the current task (signal %s)", signum)
        self.stopping.set()

    def run(self) -> None:
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        log.info("worker %s started", self.id)
        while not self.stopping.is_set():
            with SessionLocal() as db:
                task = process_next(db, self.id, self.deps)
            if task is None:
                # Nothing due: wait a moment. The jitter keeps many idle
                # workers from polling Postgres in lockstep.
                self.stopping.wait(
                    settings.worker_poll_seconds * random.uniform(0.5, 1.5)
                )
        log.info("worker %s stopped", self.id)


def main() -> None:
    parser = argparse.ArgumentParser(description="HireTrack background worker")
    parser.add_argument(
        "command",
        nargs="?",
        default="run",
        choices=["run", "stats", "retry-dead", "cleanup-uploads"],
    )
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )

    if args.command == "run":
        Worker().run()
        return
    with SessionLocal() as db:
        db.info[BYPASS_KEY] = True  # maintenance commands run as the table owner
        if args.command == "stats":
            print(queue.stats(db) or "no tasks yet")
        elif args.command == "retry-dead":
            print(f"requeued {queue.retry_dead(db)} dead task(s)")
        else:
            removed = ResumeUploadService(db, get_storage()).cleanup_abandoned()
            print(f"removed {removed} abandoned upload(s)")


if __name__ == "__main__":
    main()
