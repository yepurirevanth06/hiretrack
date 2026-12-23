from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Response, UploadFile, status
from fastapi.responses import RedirectResponse

from app.ai.embeddings import Embedder, get_embedder
from app.api.deps import CurrentCandidate, DbSession
from app.api.responses import AUTH_ERRORS, error
from app.core.config import settings
from app.core.exceptions import PayloadTooLargeError
from app.core.rate_limit import RateLimiter, get_rate_limiter
from app.models import Resume, Task
from app.schemas.application import ApplicationDetail
from app.schemas.job import JobRead
from app.schemas.matching import JobMatch, MatchExplanation
from app.schemas.resume import (
    PresignedUploadRead,
    ResumeCreate,
    ResumeRead,
    ResumeUploadCompleted,
    ResumeUploadCreate,
    ResumeUploadStarted,
)
from app.schemas.resume_profile import ResumeProfileRead
from app.schemas.task import TaskRead
from app.services.application_service import ApplicationService
from app.services.candidate_service import CandidateService
from app.services.matching_service import MatchingService
from app.services.resume_ai_service import ResumeAIService
from app.services.resume_upload_service import MAX_RESUME_BYTES, ResumeUploadService
from app.storage import ObjectStorage, get_storage
from app.tasks import queue

MAX_UPLOAD_BYTES = MAX_RESUME_BYTES
EmbedderDep = Annotated[Embedder, Depends(get_embedder)]
Storage = Annotated[ObjectStorage, Depends(get_storage)]

router = APIRouter(prefix="/me", tags=["me"])


@router.post(
    "/resumes",
    response_model=ResumeRead,
    status_code=status.HTTP_201_CREATED,
    responses={**AUTH_ERRORS, **error(409, "Resume already in library")},
    deprecated=True,
)
def add_my_resume(data: ResumeCreate, db: DbSession, user: CurrentCandidate) -> Resume:
    """Deprecated: registers a resume from a key and hash the client supplies,
    with no file. Use `POST /me/resumes/uploads`. Resumes added this way can't
    be downloaded, since nothing proves the key points at their own file."""
    return CandidateService(db).add_resume(user.candidate_id, data)


@router.post(
    "/resumes/uploads",
    response_model=ResumeUploadStarted,
    status_code=status.HTTP_201_CREATED,
    responses=AUTH_ERRORS,
)
def start_resume_upload(
    data: ResumeUploadCreate, db: DbSession, user: CurrentCandidate, storage: Storage
) -> ResumeUploadStarted:
    """Step 1 of an upload: returns a pending resume and a presigned form that
    lets the browser upload the file straight to storage (PDF or text, up to
    2 MB, valid for 10 minutes). The file never passes through this API."""
    resume, upload = ResumeUploadService(db, storage).start(user, data)
    return ResumeUploadStarted(
        resume=ResumeRead.model_validate(resume),
        upload=PresignedUploadRead(
            url=upload.url,
            fields=upload.fields,
            expires_in_seconds=settings.upload_url_seconds,
        ),
    )


@router.post(
    "/resumes/{resume_id}/complete",
    response_model=ResumeUploadCompleted,
    responses={
        **AUTH_ERRORS,
        **error(404, "Resume not found"),
        **error(409, "Nothing uploaded yet, or the file is already in your library"),
        **error(413, "File too large"),
        **error(422, "Not a readable PDF or text file"),
        **error(429, "Hourly parsing limit reached"),
    },
)
def complete_resume_upload(
    resume_id: int,
    db: DbSession,
    user: CurrentCandidate,
    storage: Storage,
    limiter: Annotated[RateLimiter, Depends(get_rate_limiter)],
    response: Response,
) -> ResumeUploadCompleted:
    """Step 3, after the browser uploaded the file: the server reads it back,
    checks it really is what it claims, computes its SHA-256 and queues it
    for AI parsing. Safe to call again; repeats return the same task."""
    response.headers.update(limiter.hit("resume_parse", str(user.id)).headers())
    resume = ResumeUploadService(db, storage).complete(user, resume_id)
    task, _ = queue.enqueue(
        db,
        kind="parse_resume",
        payload={"resume_id": resume.id},  # the worker reads the file from storage
        user_id=user.id,
        idempotency_key=f"resume-{resume.id}-upload",
    )
    db.commit()
    return ResumeUploadCompleted(
        resume=ResumeRead.model_validate(resume),
        parse_task=TaskRead.model_validate(task),
    )


@router.get(
    "/resumes/{resume_id}/file",
    status_code=status.HTTP_307_TEMPORARY_REDIRECT,
    responses={**AUTH_ERRORS, **error(404, "Resume not found or has no stored file")},
)
def download_my_resume(
    resume_id: int, db: DbSession, user: CurrentCandidate, storage: Storage
) -> RedirectResponse:
    """Redirects to a download link that expires in 5 minutes."""
    url = ResumeUploadService(db, storage).own_download_url(user, resume_id)
    return RedirectResponse(url, status_code=status.HTTP_307_TEMPORARY_REDIRECT)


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
    deprecated=True,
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
    """Deprecated: sends the file through the API. Use the storage upload
    (`POST /me/resumes/uploads`), which parses automatically on completion.

    Upload the resume file (PDF or text) to be parsed in the background.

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
