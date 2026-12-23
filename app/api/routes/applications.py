from typing import Annotated

from fastapi import APIRouter, Depends, status
from fastapi.responses import RedirectResponse

from app.ai.embeddings import Embedder, get_embedder
from app.api.deps import CurrentCandidate, CurrentRecruiter, CurrentUser, DbSession
from app.api.responses import AUTH_ERRORS, error
from app.models import Application, AuditEvent
from app.schemas.application import (
    ApplicationCreate,
    ApplicationRead,
    ApplicationStatusUpdate,
)
from app.schemas.audit import AuditEventRead
from app.schemas.matching import MatchExplanation, RankedApplicant
from app.services.application_service import ApplicationService
from app.services.matching_service import MatchingService
from app.services.resume_upload_service import ResumeUploadService
from app.storage import ObjectStorage, get_storage

router = APIRouter(tags=["applications"])


@router.post(
    "/jobs/{job_id}/applications",
    response_model=ApplicationRead,
    status_code=status.HTTP_201_CREATED,
    responses={
        **AUTH_ERRORS,
        **error(404, "Job or resume not found"),
        **error(409, "Already applied"),
    },
)
def apply_to_job(
    job_id: int, data: ApplicationCreate, db: DbSession, user: CurrentCandidate
) -> Application:
    return ApplicationService(db).apply(
        job_id, user.candidate_id, data.resume_id, actor_user_id=user.id
    )


@router.get(
    "/jobs/{job_id}/applications",
    response_model=list[ApplicationRead],
    responses={**AUTH_ERRORS, **error(404, "Job not found")},
)
def list_job_applications(
    job_id: int, db: DbSession, user: CurrentRecruiter
) -> list[Application]:
    return ApplicationService(db).list_for_job(job_id, user)


@router.get(
    "/jobs/{job_id}/applications/ranked",
    response_model=list[RankedApplicant],
    responses={**AUTH_ERRORS, **error(404, "Job not found")},
)
def rank_job_applications(
    job_id: int,
    db: DbSession,
    user: CurrentRecruiter,
    embedder: Annotated[Embedder, Depends(get_embedder)],
) -> list[RankedApplicant]:
    """Active applicants ordered by how well their parsed resume fits the job.
    A decision aid for the recruiter: nothing is accepted or rejected
    automatically, and unparsed applicants are listed last, not hidden."""
    ranked = MatchingService(db, embedder).rank_applicants(job_id, user)
    return [
        RankedApplicant(
            application=ApplicationRead.model_validate(application),
            match=None
            if score is None
            else MatchExplanation.model_validate(score, from_attributes=True),
            flagged=flagged,
        )
        for application, score, flagged in ranked
    ]


@router.get(
    "/applications/{application_id}",
    response_model=ApplicationRead,
    responses={**AUTH_ERRORS, **error(404, "Application not found")},
)
def get_application(
    application_id: int, db: DbSession, user: CurrentUser
) -> Application:
    return ApplicationService(db).get_for_viewer(application_id, user)


@router.get(
    "/applications/{application_id}/resume/file",
    status_code=status.HTTP_307_TEMPORARY_REDIRECT,
    responses={**AUTH_ERRORS, **error(404, "Application not found or resume has no file")},
)
def download_application_resume(
    application_id: int,
    db: DbSession,
    user: CurrentUser,
    storage: Annotated[ObjectStorage, Depends(get_storage)],
) -> RedirectResponse:
    """The resume a candidate applied with, for the recruiters of the job's
    company (and the candidate). Redirects to a link that expires in 5 minutes.
    Row-level security on applications backs up the access check."""
    application = ApplicationService(db).get_for_viewer(application_id, user)
    url = ResumeUploadService(db, storage).download_url(application.resume)
    return RedirectResponse(url, status_code=status.HTTP_307_TEMPORARY_REDIRECT)


@router.patch(
    "/applications/{application_id}/status",
    response_model=ApplicationRead,
    responses={
        **AUTH_ERRORS,
        **error(404, "Application not found"),
        **error(409, "Status change not allowed"),
    },
)
def change_application_status(
    application_id: int, data: ApplicationStatusUpdate, db: DbSession, user: CurrentUser
) -> Application:
    return ApplicationService(db).change_status(application_id, data.status, user)


@router.get(
    "/applications/{application_id}/history",
    response_model=list[AuditEventRead],
    responses={**AUTH_ERRORS, **error(404, "Application not found")},
)
def get_application_history(
    application_id: int, db: DbSession, user: CurrentUser
) -> list[AuditEvent]:
    return ApplicationService(db).history(application_id, user)
