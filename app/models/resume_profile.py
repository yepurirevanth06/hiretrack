from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import BigInteger, ForeignKey, Index, Integer, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.ai.embeddings import EMBEDDING_DIM
from app.db.base import Base, TimestampMixin


class ResumeProfile(TimestampMixin, Base):
    """The AI-extracted, structured version of one resume."""

    __tablename__ = "resume_profiles"
    __table_args__ = (
        # Cache lookup: has this exact text already been parsed this way?
        Index("ix_resume_profiles_cache", "text_hash", "model", "prompt_version"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    resume_id: Mapped[int] = mapped_column(
        ForeignKey("resumes.id", ondelete="CASCADE"), unique=True
    )
    text_hash: Mapped[str] = mapped_column(String(64))
    model: Mapped[str] = mapped_column(String(100))
    prompt_version: Mapped[str] = mapped_column(String(20))
    data: Mapped[dict[str, Any]] = mapped_column(JSONB)
    input_tokens: Mapped[int] = mapped_column(Integer)
    output_tokens: Mapped[int] = mapped_column(Integer)
    latency_ms: Mapped[int] = mapped_column(Integer)
    # What the guardrails noticed: suspected injection patterns, skills the
    # model claimed that the resume doesn't support, contact details redacted.
    flags: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb")
    )
    # What the candidate has done, as a vector (see app/ai/matching.py). Same
    # model and size as job embeddings, so the two can be compared directly.
    embedding: Mapped[list[float] | None] = mapped_column(
        Vector(EMBEDDING_DIM), deferred=True
    )
