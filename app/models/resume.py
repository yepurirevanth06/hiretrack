from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin

if TYPE_CHECKING:
    from app.models.candidate import Candidate


class UploadStatus:
    PENDING = "pending"  # upload URL handed out, file not confirmed yet
    UPLOADED = "uploaded"  # file is in storage, checked and hashed by us


class Resume(TimestampMixin, Base):
    """A resume in a candidate's library.

    Resumes uploaded through storage (Day 22) have an upload_status. Older ones
    were created from a key and hash the client supplied and have none; they
    can't be downloaded, since nothing proves the key points at their file.
    """

    __tablename__ = "resumes"
    __table_args__ = (UniqueConstraint("candidate_id", "file_hash"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    candidate_id: Mapped[int] = mapped_column(
        ForeignKey("candidates.id", ondelete="RESTRICT")
    )
    name: Mapped[str] = mapped_column(String(200))
    file_key: Mapped[str] = mapped_column(String(500))
    # SHA-256 of the content. For uploads we compute it ourselves once the file
    # arrives, so it's unknown (NULL) while the upload is pending.
    file_hash: Mapped[str | None] = mapped_column(String(64))
    upload_status: Mapped[str | None] = mapped_column(String(20))
    content_type: Mapped[str | None] = mapped_column(String(100))
    size_bytes: Mapped[int | None] = mapped_column(Integer)
    uploaded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True))

    candidate: Mapped["Candidate"] = relationship(back_populates="resumes")
