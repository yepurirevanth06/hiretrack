from typing import TYPE_CHECKING

from pgvector.sqlalchemy import Vector
from sqlalchemy import BigInteger, ForeignKey, Index, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.ai.embeddings import EMBEDDING_DIM
from app.db.base import Base, TimestampMixin
from app.models.enums import EmploymentType, JobStatus, enum_column

if TYPE_CHECKING:
    from app.models.application import Application
    from app.models.company import Company


class Job(TimestampMixin, Base):
    __tablename__ = "jobs"
    __table_args__ = (
        Index("ix_jobs_company_id_status", "company_id", "status"),
        Index("ix_jobs_status_created_at_id", "status", "created_at", "id"),
        Index("ix_jobs_created_at_id", "created_at", "id"),
        # Approximate nearest-neighbour index for semantic search. Partial:
        # only open jobs are searchable, so only they are indexed. That keeps
        # the graph small and avoids the "filter after the vector search"
        # problem, where most nearest neighbours get thrown away as closed.
        Index(
            "ix_jobs_embedding_hnsw_open",
            "embedding",
            postgresql_using="hnsw",
            postgresql_with={"m": 16, "ef_construction": 64},
            postgresql_ops={"embedding": "vector_cosine_ops"},
            postgresql_where=text("status = 'open'"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="RESTRICT")
    )
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text)
    location: Mapped[str] = mapped_column(String(200))
    employment_type: Mapped[EmploymentType] = mapped_column(
        enum_column(EmploymentType, "employment_type")
    )
    status: Mapped[JobStatus] = mapped_column(
        enum_column(JobStatus, "job_status"),
        default=JobStatus.DRAFT,
        server_default=JobStatus.DRAFT.value,
    )

    # 384 numbers describing what the job is about. Deferred: normal queries
    # don't load it, so listing jobs doesn't pull ~1.5 KB of floats per row.
    embedding: Mapped[list[float] | None] = mapped_column(
        Vector(EMBEDDING_DIM), deferred=True
    )

    company: Mapped["Company"] = relationship(back_populates="jobs")
    applications: Mapped[list["Application"]
                         ] = relationship(back_populates="job")
