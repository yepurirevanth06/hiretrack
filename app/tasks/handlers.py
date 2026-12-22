"""What each kind of task does, and which failures are worth retrying."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from app.ai.embeddings import Embedder
from app.ai.llm import LLMClient
from app.core.exceptions import NotFoundError
from app.db.tenant import set_tenant
from app.models import User
from app.models.task import Task
from app.services.resume_ai_service import ResumeAIService


class PermanentTaskError(Exception):
    """Retrying can't help (the resume was deleted, the task is malformed), so
    the task goes straight to the dead-letter state instead of using up its
    attempts. Any other exception is treated as temporary and retried."""


@dataclass
class TaskDeps:
    llm: Callable[[], LLMClient]
    embedder: Callable[[], Embedder]


def parse_resume(db: Session, task: Task, deps: TaskDeps) -> dict[str, Any]:
    user = db.get(User, task.user_id)
    if user is None or not user.is_active:
        raise PermanentTaskError("the user no longer exists or is deactivated")
    # Same row-level security context the request would have had.
    set_tenant(db, company_id=user.company_id, candidate_id=user.candidate_id)
    resume_id = task.payload["resume_id"]
    try:
        profile, cached = ResumeAIService(db, deps.llm(), deps.embedder()).parse_text(
            resume_id, user, task.payload["text"]
        )
    except NotFoundError as exc:  # deleted while the task waited in the queue
        raise PermanentTaskError(str(exc)) from exc
    return {"resume_id": resume_id, "profile_id": profile.id, "cached": cached}


HANDLERS: dict[str, Callable[[Session, Task, TaskDeps], dict[str, Any]]] = {
    "parse_resume": parse_resume,
}
