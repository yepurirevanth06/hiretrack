"""What each kind of task does, and which failures are worth retrying."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from app.ai.embeddings import Embedder
from app.ai.llm import LLMClient
from app.ai.resume_parser import extract_text
from app.core.exceptions import NotFoundError, UnprocessableError
from app.db.tenant import set_tenant
from app.models import Resume, User
from app.models.resume import UploadStatus
from app.models.task import Task
from app.notifications import service as notifications
from app.notifications.mailer import Mailer, PermanentEmailError
from app.services.resume_ai_service import ResumeAIService
from app.services.resume_upload_service import MAX_RESUME_BYTES
from app.storage import ObjectStorage


class PermanentTaskError(Exception):
    """Retrying can't help (the resume was deleted, the task is malformed), so
    the task goes straight to the dead-letter state instead of using up its
    attempts. Any other exception is treated as temporary and retried."""


@dataclass
class TaskDeps:
    llm: Callable[[], LLMClient]
    embedder: Callable[[], Embedder]
    storage: Callable[[], ObjectStorage]
    mailer: Callable[[], Mailer]


def parse_resume(db: Session, task: Task, deps: TaskDeps) -> dict[str, Any]:
    user = db.get(User, task.user_id)
    if user is None or not user.is_active:
        raise PermanentTaskError("the user no longer exists or is deactivated")
    # Same row-level security context the request would have had.
    set_tenant(db, company_id=user.company_id, candidate_id=user.candidate_id)
    resume_id = task.payload["resume_id"]
    service = ResumeAIService(db, deps.llm(), deps.embedder())
    try:
        text = task.payload.get("text")  # tasks from the deprecated upload carry it
        if text is None:
            text = _text_from_storage(db, resume_id, deps.storage())
        profile, cached = service.parse_text(resume_id, user, text)
    except (NotFoundError, UnprocessableError) as exc:
        # Deleted while queued, or a file that can't be read: retrying won't help.
        raise PermanentTaskError(str(exc)) from exc
    return {"resume_id": resume_id, "profile_id": profile.id, "cached": cached}


def _text_from_storage(db: Session, resume_id: int, storage: ObjectStorage) -> str:
    resume = db.get(Resume, resume_id)
    if resume is None or resume.upload_status != UploadStatus.UPLOADED:
        raise NotFoundError(f"Resume {resume_id} has no stored file")
    # A storage outage raises a boto error here, which is retried like any other.
    data = storage.read(resume.file_key, MAX_RESUME_BYTES)
    return extract_text(data, resume.content_type)


def send_email(db: Session, task: Task, deps: TaskDeps) -> dict[str, Any]:
    notification_id = task.payload["notification_id"]
    try:
        return notifications.deliver_email(db, notification_id, deps.mailer())
    except PermanentEmailError as exc:  # a bad address: retrying gets the same "no"
        db.rollback()
        notifications.mark_failed(db, notification_id)
        raise PermanentTaskError(str(exc)) from exc


HANDLERS: dict[str, Callable[[Session, Task, TaskDeps], dict[str, Any]]] = {
    "parse_resume": parse_resume,
    "send_email": send_email,
}
