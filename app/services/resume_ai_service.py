from typing import Any

from sqlalchemy.orm import Session

from app.ai.embeddings import Embedder
from app.ai.llm import LLMClient
from app.ai.matching import profile_text
from app.ai.resume_parser import extract_text
from app.ai.resume_pipeline import PreparedResume, flags_for, prepare, run_model
from app.core.config import settings
from app.core.exceptions import NotFoundError
from app.models import Resume, ResumeProfile, User
from app.repositories.audit_repository import AuditRepository
from app.repositories.resume_profile_repository import ResumeProfileRepository
from app.repositories.resume_repository import ResumeRepository


class ResumeAIService:
    def __init__(
        self,
        db: Session,
        llm: LLMClient | None = None,
        embedder: Embedder | None = None,
    ) -> None:
        self.db = db
        self.llm = llm
        self.embedder = embedder
        self.resumes = ResumeRepository(db)
        self.profiles = ResumeProfileRepository(db)
        self.audit = AuditRepository(db)

    def read_upload(
        self, resume_id: int, user: User, file: bytes, content_type: str | None
    ) -> str:
        """The checks that can fail fast, done while the user waits: the resume
        is theirs and the file is readable. The slow part (the LLM) runs later
        in a worker, from the text returned here."""
        self._own_resume(resume_id, user)
        return extract_text(file, content_type)

    def parse_text(self, resume_id: int, user: User, text: str) -> tuple[ResumeProfile, bool]:
        """Safe to run twice for the same input (the queue delivers at least
        once): it replaces the resume's one profile instead of adding another."""
        self._own_resume(resume_id, user)
        # Guarded and unguarded runs get different versions, so they never
        # share cache entries.
        prepared = prepare(text, guarded=settings.guardrails_enabled)
        model = getattr(self.llm, "model", "unknown")

        cached = self.profiles.find_cached(prepared.digest, model, prepared.version)
        if cached is not None:
            # Same text, same model, same prompt: the answer (and what the
            # guardrails found) would be the same, so reuse it.
            values: dict[str, Any] = {
                "data": cached.data,
                "model": cached.model,
                "input_tokens": 0,
                "output_tokens": 0,
                "latency_ms": 0,
                "flags": cached.flags,
            }
            return self._save(resume_id, user, prepared, values, from_cache=True), True

        # An LLM call can take seconds. End the transaction first, so we don't
        # hold a database connection (and any row locks) while we wait.
        self.db.commit()

        assert self.llm is not None
        outcome = run_model(self.llm, prepared)
        values = {
            "data": outcome.data.model_dump(),
            "model": model,
            "input_tokens": outcome.input_tokens,
            "output_tokens": outcome.output_tokens,
            "latency_ms": outcome.latency_ms,
            "flags": flags_for(prepared, outcome),
        }
        return self._save(resume_id, user, prepared, values, from_cache=False), False

    def get_profile(self, resume_id: int, user: User) -> ResumeProfile:
        self._own_resume(resume_id, user)
        profile = self.profiles.get_for_resume(resume_id)
        if profile is None:
            raise NotFoundError(f"Resume {resume_id} hasn't been parsed yet")
        return profile

    def _own_resume(self, resume_id: int, user: User) -> Resume:
        resume = self.resumes.get(resume_id)
        if (
            resume is None
            or resume.candidate_id != user.candidate_id
            or resume.deleted_at
        ):
            raise NotFoundError(f"Resume {resume_id} not found")
        return resume

    def _save(
        self,
        resume_id: int,
        user: User,
        prepared: PreparedResume,
        values: dict[str, Any],
        *,
        from_cache: bool,
    ) -> ResumeProfile:
        if self.embedder is not None:
            # Local and fast, so done right away: matching needs it (Day 14).
            [values["embedding"]] = self.embedder.embed_documents(
                [profile_text(values["data"])]
            )
        profile = self.profiles.get_for_resume(resume_id)
        if profile is None:
            profile = self.profiles.add(
                ResumeProfile(
                    resume_id=resume_id,
                    text_hash=prepared.digest,
                    prompt_version=prepared.version,
                    **values,
                )
            )
        else:  # re-parsing replaces the previous result
            profile.text_hash = prepared.digest
            profile.prompt_version = prepared.version
            for key, value in values.items():
                setattr(profile, key, value)

        self.audit.record(
            actor_user_id=user.id,
            action="resume.parsed",
            entity_type="resume",
            entity_id=resume_id,
            details={
                "model": values["model"],
                "cached": from_cache,
                "input_tokens": values["input_tokens"],
                "output_tokens": values["output_tokens"],
                "latency_ms": values["latency_ms"],
                "skills_removed": len(values["flags"].get("skills_removed", [])),
            },
        )
        patterns = values["flags"].get("injection_patterns", [])
        if patterns:
            # Its own event, so suspicious uploads are easy to find and count.
            self.audit.record(
                actor_user_id=user.id,
                action="resume.injection_suspected",
                entity_type="resume",
                entity_id=resume_id,
                details={
                    "patterns": patterns,
                    "skills_removed": values["flags"].get("skills_removed", []),
                },
            )
        self.db.commit()
        self.db.refresh(profile)
        return profile
