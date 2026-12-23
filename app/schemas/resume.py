from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.task import TaskRead


class ResumeCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    file_key: str = Field(min_length=1, max_length=500)
    file_hash: str = Field(pattern=r"^[a-f0-9]{64}$")


class ResumeRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    candidate_id: int
    name: str
    file_key: str
    file_hash: str | None
    upload_status: str | None
    content_type: str | None
    size_bytes: int | None
    created_at: datetime


class ResumeUploadCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    content_type: Literal["application/pdf", "text/plain"]


class PresignedUploadRead(BaseModel):
    url: str
    fields: dict[str, str]
    expires_in_seconds: int


class ResumeUploadStarted(BaseModel):
    """Upload the file with a multipart POST to `upload.url`, sending every
    entry of `upload.fields` as a form field and the file last, as `file`.
    Then call `POST /me/resumes/{id}/complete`."""

    resume: ResumeRead
    upload: PresignedUploadRead


class ResumeUploadCompleted(BaseModel):
    resume: ResumeRead
    parse_task: TaskRead
