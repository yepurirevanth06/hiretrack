from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict


class NotificationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    kind: str
    title: str
    body: str
    data: dict[str, Any]
    email_status: str
    read_at: datetime | None
    created_at: datetime


class NotificationPreferences(BaseModel):
    """Which emails you want. In-app notifications always arrive."""

    new_applicant: bool = True
    status_changed: bool = True
