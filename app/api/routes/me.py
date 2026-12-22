from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Response, UploadFile, status

from app.ai.embeddings import Embedder, get_embedder
from app.api.deps import CurrentCandidate, DbSession
from app.api.responses import AUTH_ERRORS, error
from app.core.exceptions import PayloadTooLargeError
from app.core.rate_limit import RateLimiter, get_rate_limiter
from app.models import Resume, Task
from app.schemas.application import ApplicationDetail
from app.schemas.job import JobRead
from app.schemas.matching import JobMatch, MatchExplanation
from app.schemas.resume import ResumeCreate, ResumeRead
from app.schemas.resume_profile import ResumeProfileRead
from app.schemas.task import TaskRead
from app.services.application_service import ApplicationService
from app.services.candidate_service import CandidateService
from app.services.matching_service import MatchingService
from app.services.resume_ai_service import ResumeAIService
from app.tasks import queue

MAX_UPLOAD_BYTES = 2 * 1024 * 1024  # 2 MB is plenty for a text resume
EmbedderDep = Annotated[Embedder, Depends(get_embedder)]

router = APIRouter(prefix="/me", tags=["me"])


@router.post(
    "/resumes",
    response_model=ResumeRead,
    status_code=status.HTTP_201_CREATED,
    responses={**AUTH_ERRORS, **error(409, "Resume already in library")},
)
def add_my_resume(data: ResumeCreate, db: DbSession, user: CurrentCandidate) -> Resume:
    return CandidateService(db).add_resume(user.candidate_id, data)


@router.get("/resumes", response_model=list[ResumeRead], responses=AUTH_ERRORS)
def list_my_resumes(db: DbSession, user: CurrentCandidate) -> list[Resume]:
    return CandidateService(db).list_resumes(user.candidate_id)


@router.get(
    "/applications", response_model=list[ApplicationDetail], responses=AUTH_ERRORS
)
def list_my_applications(
    db: DbSession, user: CurrentCandidate
) -> list[ApplicationDetail]:
    applications = ApplicationService(db).list_for_candidate(user.candidate_id)
    return [ApplicationDetail.model_validate(app) for app in applications]


@router.post(
    "/resumes/{resume_id}/parse",
    response_model=TaskRead,
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        **AUTH_ERRORS,
        **error(404, "Resume not found"),
        **error(413, "File too large"),
        **error(422, "Unreadable file"),
        **error(429, "Hourly parsing limit reached"),
        **error(503, "Rate limiter unavailable"),
    },
)
def parse_my_resume(
    resume_id: int,
    file: UploadFile,
    db: DbSession,
    user: CurrentCandidate,
    limiter: Annotated[RateLimiter, Depends(get_rate_limiter)],
    response: Response,
    idempotency_key: Annotated[str | None, Header(max_length=100)] = None,
) -> Task:
    """Upload the resume file (PDF or text) to be parsed in the background.

    Returns 202 right away with a task to poll at `GET /tasks/{id}`; a worker
    has an LLM extract skills, experience and education, retrying if the AI
    provider is down, and the result appears at `GET /me/resumes/{id}/profile`.
    The file is checked first, so a bad file still fails here, immediately.
    Send an `Idempotency-Key` header to make retries of this request safe.
    Limited per user per hour, since every parse is a paid AI call."""
    response.headers.update(limiter.hit("resume_parse", str(user.id)).headers())
    content = file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise PayloadTooLargeError("Resume files can be at most 2 MB")
    text = ResumeAIService(db).read_upload(resume_id, user, content, file.content_type)
    task, _ = queue.enqueue(
        db,
        kind="parse_resume",
        payload={"resume_id": resume_id, "text": text},
        user_id=user.id,
        idempotency_key=idempotency_key,
    )
    db.commit()
    response.headers["Location"] = f"/tasks/{task.id}"
    return task


@router.get(
    "/resumes/{resume_id}/profile",
    response_model=ResumeProfileRead,
    responses={**AUTH_ERRORS, **error(404, "Resume not found or not parsed yet")},
)
def get_my_resume_profile(
    resume_id: int, db: DbSession, user: CurrentCandidate
) -> ResumeProfileRead:
    profile = ResumeAIService(db).get_profile(resume_id, user)
    return ResumeProfileRead.model_validate(profile)


@router.get(
    "/job-matches",
    response_model=list[JobMatch],
    responses={**AUTH_ERRORS, **error(404, "Resume not found or not parsed yet")},
)
def get_my_job_matches(
    db: DbSession,
    user: CurrentCandidate,
    embedder: EmbedderDep,
    resume_id: Annotated[int, Query(description="A resume you have parsed")],
    limit: Annotated[int, Query(ge=1, le=20)] = 10,
) -> list[JobMatch]:
    """Open jobs that fit this resume, best first, with the skills you match
    and the ones the job asks for that your resume doesn't list."""
    matches = MatchingService(db, embedder).jobs_for_candidate(
        resume_id, user, limit=limit
    )
    return [
        JobMatch(
            job=JobRead.model_validate(job),
            match=MatchExplanation.model_validate(score, from_attributes=True),
        )
        for job, score in matches
    ]
