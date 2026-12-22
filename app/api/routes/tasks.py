from fastapi import APIRouter

from app.api.deps import CurrentUser, DbSession
from app.api.responses import AUTH_ERRORS, error
from app.core.exceptions import NotFoundError
from app.models import Task
from app.schemas.task import TaskRead

router = APIRouter(prefix="/tasks", tags=["tasks"])


@router.get(
    "/{task_id}",
    response_model=TaskRead,
    responses={**AUTH_ERRORS, **error(404, "Task not found")},
)
def get_task(task_id: int, db: DbSession, user: CurrentUser) -> Task:
    """Check on a background task you started."""
    task = db.get(Task, task_id)
    if task is None or task.user_id != user.id:  # someone else's looks missing
        raise NotFoundError(f"Task {task_id} not found")
    return task
