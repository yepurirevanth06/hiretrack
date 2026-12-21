from sqlalchemy.orm import Session

from app.ai.embeddings import Embedder, job_text
from app.ai.matching import MatchScore, cosine_similarity, profile_text, score_match
from app.ai.skills import canonicalize, extract_skills
from app.models import Application, Job, ResumeProfile, User
from app.repositories.job_repository import JobRepository
from app.repositories.resume_profile_repository import ResumeProfileRepository
from app.services.application_service import ApplicationService
from app.services.application_workflow import ACTIVE_STATUSES
from app.services.resume_ai_service import ResumeAIService

# Stage 1 fetches more jobs than we return, then stage 2 re-ranks them with
# the full score. The vector index alone only knows about meaning, not skills.
CANDIDATE_POOL = 5
MAX_POOL = 100


class MatchingService:
    def __init__(self, db: Session, embedder: Embedder) -> None:
        self.db = db
        self.embedder = embedder
        self.jobs = JobRepository(db)
        self.profiles = ResumeProfileRepository(db)

    def jobs_for_candidate(
        self, resume_id: int, user: User, *, limit: int
    ) -> list[tuple[Job, MatchScore]]:
        """Open jobs that fit one of the candidate's parsed resumes, best first."""
        profile = ResumeAIService(self.db).get_profile(
            resume_id, user
        )  # 404 if not theirs
        vector = self._profile_vector(profile)
        skills = canonicalize(profile.data.get("skills", []))

        # Stage 1: approximate nearest neighbours through the HNSW index.
        pool = self.jobs.search_similar(
            vector, limit=min(limit * CANDIDATE_POOL, MAX_POOL)
        )
        # Stage 2: exact scoring of that small pool, with skills included.
        scored = [
            (job, score_match(1 - distance, skills, self._job_skills(job)))
            for job, distance in pool
        ]
        scored.sort(key=lambda pair: pair[1].score, reverse=True)
        return scored[:limit]

    def rank_applicants(
        self, job_id: int, user: User
    ) -> list[tuple[Application, MatchScore | None, bool]]:
        """A job's active applicants ordered by fit, for the recruiter.

        Ranking only: nothing is rejected or moved automatically. Applicants
        whose resume hasn't been parsed are listed last, unscored, rather than
        hidden, so a human still sees everyone. The bool says whether the
        guardrails flagged the resume, so the recruiter knows to look closer.
        """
        applications = [
            application
            for application in ApplicationService(self.db).list_for_job(job_id, user)
            if application.status in ACTIVE_STATUSES
        ]
        job = self.jobs.get(job_id)
        assert job is not None  # list_for_job already checked it exists
        job_vector = job.embedding
        if job_vector is None:
            [job_vector] = self.embedder.embed_documents(
                [job_text(job.title, job.location, job.description)]
            )
        job_vector = list(job_vector)
        job_skills = self._job_skills(job)

        profiles = self.profiles.get_for_resumes([a.resume_id for a in applications])
        ranked: list[tuple[Application, MatchScore | None, bool]] = []
        for application in applications:
            profile = profiles.get(application.resume_id)
            if profile is None:
                ranked.append((application, None, False))
                continue
            similarity = cosine_similarity(self._profile_vector(profile), job_vector)
            skills = canonicalize(profile.data.get("skills", []))
            flagged = bool((profile.flags or {}).get("injection_patterns"))
            ranked.append(
                (application, score_match(similarity, skills, job_skills), flagged)
            )

        # Scored applicants first, best score first; unparsed ones at the end.
        ranked.sort(
            key=lambda pair: (pair[1] is None, -(pair[1].score if pair[1] else 0.0))
        )
        return ranked

    def _profile_vector(self, profile: ResumeProfile) -> list[float]:
        if profile.embedding is not None:
            return list(profile.embedding)
        # Parsed before Day 14 (no stored embedding): compute it on the fly.
        return self.embedder.embed_documents([profile_text(profile.data)])[0]

    @staticmethod
    def _job_skills(job: Job) -> set[str]:
        return extract_skills(f"{job.title}\n{job.description}")
