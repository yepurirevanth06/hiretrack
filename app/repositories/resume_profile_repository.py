from sqlalchemy import select
from sqlalchemy.orm import Session, undefer

from app.models import ResumeProfile


class ResumeProfileRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def get_for_resume(self, resume_id: int) -> ResumeProfile | None:
        return self.db.scalar(
            select(ResumeProfile).where(ResumeProfile.resume_id == resume_id)
        )

    def find_cached(
        self, text_hash: str, model: str, prompt_version: str
    ) -> ResumeProfile | None:
        return self.db.scalar(
            select(ResumeProfile)
            .where(
                ResumeProfile.text_hash == text_hash,
                ResumeProfile.model == model,
                ResumeProfile.prompt_version == prompt_version,
            )
            .limit(1)
        )

    def add(self, profile: ResumeProfile) -> ResumeProfile:
        self.db.add(profile)
        self.db.flush()
        return profile

    def get_for_resumes(self, resume_ids: list[int]) -> dict[int, ResumeProfile]:
        """Profiles for many resumes in one query (no N+1), embeddings included."""
        if not resume_ids:
            return {}
        query = (
            select(ResumeProfile)
            .where(ResumeProfile.resume_id.in_(resume_ids))
            .options(undefer(ResumeProfile.embedding))
        )
        return {profile.resume_id: profile for profile in self.db.scalars(query)}
