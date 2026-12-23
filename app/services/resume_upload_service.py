"""Resume uploads through object storage: hand out an upload form, then check
what actually arrived before trusting it.

    1. start()    -> a pending resume and a presigned POST for one object
    2. (browser)  -> uploads the file straight to storage
    3. complete() -> we read the object back and verify it ourselves

Why verify after the storage server already enforced the form's conditions?
Because the client declared the type and size, and could be lying about what
the bytes are: a "PDF" may be HTML, and the hash a client reports proves
nothing. So the server computes the SHA-256 itself and checks the content.
"""

import hashlib
import logging
import uuid
from datetime import UTC, datetime, timedelta

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.ai.resume_parser import extract_text
from app.core.config import settings
from app.core.exceptions import (
    ConflictError,
    NotFoundError,
    PayloadTooLargeError,
    UnprocessableError,
)
from app.models import Resume, User
from app.models.resume import UploadStatus
from app.repositories.resume_repository import ResumeRepository
from app.schemas.resume import ResumeUploadCreate
from app.storage import ObjectStorage, PresignedUpload

log = logging.getLogger(__name__)

MAX_RESUME_BYTES = 2 * 1024 * 1024  # 2 MB is plenty for a resume
EXTENSIONS = {"application/pdf": ".pdf", "text/plain": ".txt"}


def check_content(data: bytes, content_type: str) -> None:
    """Does the content match its declared type? (Never trust Content-Type.)"""
    if content_type == "application/pdf" and not data.startswith(b"%PDF-"):
        raise UnprocessableError("This file says it's a PDF but isn't one")
    if content_type == "text/plain":
        if b"\x00" in data:
            raise UnprocessableError(
                "This file says it's text but contains binary data"
            )
        try:
            data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise UnprocessableError("Text resumes must be UTF-8") from exc
    extract_text(data, content_type)  # readable, enough text, page limit


class ResumeUploadService:
    def __init__(self, db: Session, storage: ObjectStorage) -> None:
        self.db = db
        self.storage = storage
        self.resumes = ResumeRepository(db)

    def start(
        self, user: User, data: ResumeUploadCreate
    ) -> tuple[Resume, PresignedUpload]:
        # We choose the key: random, under the candidate's own prefix. The
        # client never names a storage location.
        key = f"resumes/{user.candidate_id}/{uuid.uuid4().hex}{EXTENSIONS[data.content_type]}"
        resume = Resume(
            candidate_id=user.candidate_id,
            name=data.name,
            file_key=key,
            upload_status=UploadStatus.PENDING,
            content_type=data.content_type,
        )
        self.resumes.add(resume)
        self.db.commit()
        self.db.refresh(resume)
        upload = self.storage.presign_upload(
            key, data.content_type, MAX_RESUME_BYTES, settings.upload_url_seconds
        )
        return resume, upload

    def complete(self, user: User, resume_id: int) -> Resume:
        """Verify the uploaded file. Safe to call again: an already verified
        resume is returned as it is."""
        resume = self._own(resume_id, user)
        if resume.upload_status == UploadStatus.UPLOADED:
            return resume
        if resume.upload_status != UploadStatus.PENDING:
            raise ConflictError("This resume wasn't uploaded through storage")
        assert resume.content_type is not None

        if self.storage.size(resume.file_key) is None:
            raise ConflictError("No file has been uploaded for this resume yet")
        data = self.storage.read(resume.file_key, MAX_RESUME_BYTES)
        try:
            if len(data) > MAX_RESUME_BYTES:
                raise PayloadTooLargeError("Resume files can be at most 2 MB")
            check_content(data, resume.content_type)
        except (PayloadTooLargeError, UnprocessableError):
            # Don't keep a file we've rejected; the candidate can upload again.
            self.storage.delete(resume.file_key)
            raise

        digest = hashlib.sha256(data).hexdigest()
        existing = self.resumes.get_by_hash(user.candidate_id, digest)
        if existing is not None and existing.id != resume.id:
            self._discard(resume)
            raise ConflictError(
                f"This file is already in your library as resume {existing.id}"
            )

        resume.file_hash = digest
        resume.size_bytes = len(data)
        resume.upload_status = UploadStatus.UPLOADED
        resume.uploaded_at = datetime.now(UTC)
        try:
            self.db.commit()
        except IntegrityError as exc:  # the same file completed twice at once
            self.db.rollback()
            raise ConflictError("This file is already in your library") from exc
        self.db.refresh(resume)
        return resume

    def download_url(self, resume: Resume) -> str:
        if (
            resume.upload_status != UploadStatus.UPLOADED
            or resume.deleted_at is not None
        ):
            # Includes older resumes whose key came from the client: handing
            # out a URL for a client-chosen key could expose anyone's file.
            raise NotFoundError(f"Resume {resume.id} has no stored file")
        extension = EXTENSIONS.get(resume.content_type or "", "")
        return self.storage.presign_download(
            resume.file_key, f"{resume.name}{extension}", settings.download_url_seconds
        )

    def own_download_url(self, user: User, resume_id: int) -> str:
        return self.download_url(self._own(resume_id, user))

    def cleanup_abandoned(self, older_than: timedelta = timedelta(days=1)) -> int:
        """Delete pending uploads nobody completed, and their files if any."""
        cutoff = datetime.now(UTC) - older_than
        stale = self.db.scalars(
            select(Resume).where(
                Resume.upload_status == UploadStatus.PENDING, Resume.created_at < cutoff
            )
        ).all()
        for resume in stale:
            self._discard(resume, commit=False)
        self.db.commit()
        return len(stale)

    def _discard(self, resume: Resume, *, commit: bool = True) -> None:
        try:
            self.storage.delete(resume.file_key)
        except (BotoCoreError, ClientError):
            log.warning("could not delete %s; it will be retried", resume.file_key)
            return
        self.db.execute(delete(Resume).where(Resume.id == resume.id))
        if commit:
            self.db.commit()

    def _own(self, resume_id: int, user: User) -> Resume:
        resume = self.resumes.get(resume_id)
        if (
            resume is None
            or resume.candidate_id != user.candidate_id
            or resume.deleted_at
        ):
            raise NotFoundError(f"Resume {resume_id} not found")
        return resume
