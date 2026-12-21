from pydantic import BaseModel

from app.schemas.application import ApplicationRead
from app.schemas.job import JobRead


class MatchExplanation(BaseModel):
    score: float  # 0.7 x similarity + 0.3 x skill coverage
    similarity: float  # meaning, from embeddings
    skill_coverage: float | None  # share of the job's skills the candidate has
    matched_skills: list[str]
    missing_skills: list[str]


class JobMatch(BaseModel):
    job: JobRead
    match: MatchExplanation


class RankedApplicant(BaseModel):
    application: ApplicationRead
    match: MatchExplanation | None  # None: resume not parsed yet
    # The resume contained text that looked like instructions to the AI.
    # Shown, not penalized: a person decides what it means.
    flagged: bool = False
