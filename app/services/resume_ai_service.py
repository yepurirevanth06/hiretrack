from typing import Any

from sqlalchemy.orm import Session

from app.ai.embeddings import Embedder
from app.ai.guardrails import (
    evidence_text,
    ground_skills,
    neutralize,
    redact_pii,
    scan_for_injection,
)
from app.ai.llm import LLMClient
from app.ai.matching import profile_text
from app.ai.resume_parser import (
    PROMPT_VERSION,
    SYSTEM_PROMPT,
    ParsedResume,
    build_user_message,
    extract_text,
    normalize,
    text_hash,
)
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

    def parse(
        self, resume_id: int, user: User, file: bytes, content_type: str | None
    ) -> tuple[ResumeProfile, bool]:
        """Returns the stored profile and whether it came from the cache."""
        self._own_resume(resume_id, user)
        text = extract_text(file, content_type)
        guarded = settings.guardrails_enabled

        # Layers 1 and 2 (see app/ai/guardrails.py): detect, then contain.
        scan = scan_for_injection(text) if guarded else None
        if guarded:
            llm_text, pii = redact_pii(neutralize(text))
        else:
            llm_text, pii = text, {}
        # Guarded and unguarded runs must never share cache entries.
        version = PROMPT_VERSION if guarded else f"{PROMPT_VERSION}-unguarded"
        digest = text_hash(llm_text)
        model = getattr(self.llm, "model", "unknown")

        cached = self.profiles.find_cached(digest, model, version)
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
            return (
                self._save(resume_id, user, digest, version, values, from_cache=True),
                True,
            )

        # An LLM call can take seconds. End the transaction first, so we don't
        # hold a database connection (and any row locks) while we wait.
        self.db.commit()

        assert self.llm is not None
        result = self.llm.extract(
            system=SYSTEM_PROMPT, user=build_user_message(llm_text), schema=ParsedResume
        )
        data = normalize(result.output)

        # Layer 3: verify the output. Every skill must be written in the
        # resume, outside the sentences that looked like instructions.
        removed: list[str] = []
        if guarded:
            evidence = evidence_text(llm_text, scan_for_injection(llm_text))
            kept, removed = ground_skills(data.skills, evidence)
            data = data.model_copy(update={"skills": kept})

        values = {
            "data": data.model_dump(),
            "model": model,
            "input_tokens": result.input_tokens,
            "output_tokens": result.output_tokens,
            "latency_ms": result.latency_ms,
            "flags": {
                "injection_patterns": scan.patterns if scan else [],
                "skills_removed": removed,
                "pii_redacted": pii,
            },
        }
        return (
            self._save(resume_id, user, digest, version, values, from_cache=False),
            False,
        )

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
        digest: str,
        version: str,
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
                    text_hash=digest,
                    prompt_version=version,
                    **values,
                )
            )
        else:  # re-parsing replaces the previous result
            profile.text_hash = digest
            profile.prompt_version = version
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
