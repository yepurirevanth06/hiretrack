from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict


class TaskRead(BaseModel):
    """A background task. Poll GET /tasks/{id} until status is "succeeded"
    (see result) or "dead" (see last_error); "queued" with attempts > 0 means
    it failed and will be retried at run_at."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    kind: str
    status: str
    attempts: int
    max_attempts: int
    run_at: datetime
    last_error: str | None
    result: dict[str, Any] | None
    created_at: datetime
    finished_at: datetime | None
