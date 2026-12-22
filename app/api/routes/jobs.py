import hashlib
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response

from app.ai.embeddings import CachedEmbedder, Embedder, get_embedder
from app.api.deps import CurrentRecruiter, DbSession, OptionalUser
from app.api.responses import AUTH_ERRORS, error
from app.core.cache import Cache, get_cache
from app.core.config import settings
from app.models import Job
from app.models.enums import JobStatus
from app.schemas.job import JobCloseResult, JobPage, JobRead, JobSearchHit
from app.services.job_service import JobService

router = APIRouter(prefix="/jobs", tags=["jobs"])
CacheDep = Annotated[Cache, Depends(get_cache)]

# Only public data is cached: anonymous job lists and job pages, and search
# (which only ever shows open jobs). Anything that depends on who is asking,
# like a recruiter's own drafts, always goes to the database.
JOBS = "jobs"


def _mark(response: Response, hit: bool) -> None:
    response.headers["X-Cache"] = "HIT" if hit else "MISS"


@router.get(
    "",
    response_model=JobPage,
    responses={**error(400, "Invalid cursor"), **error(401, "Invalid token")},
)
def list_jobs(
    db: DbSession,
    viewer: OptionalUser,
    cache: CacheDep,
    response: Response,
    status: JobStatus | None = None,
    company_id: int | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: str | None = None,
    include_total: bool = False,
) -> JobPage | dict:
    def load() -> dict:
        items, next_cursor, total = JobService(db).list_jobs(
            status=status,
            company_id=company_id,
            limit=limit,
            cursor=cursor,
            include_total=include_total,
            viewer=viewer,
        )
        return JobPage(
            items=[JobRead.model_validate(job) for job in items],
            next_cursor=next_cursor,
            total=total,
        ).model_dump(mode="json")

    if viewer is not None:  # may include the viewer's own drafts: never cached
        return load()
    key = cache.key(JOBS, "list", status, company_id, limit, cursor, include_total)
    page, hit = cache.get_or_compute(key, settings.cache_ttl_seconds, load)
    _mark(response, hit)
    return page


@router.get("/search", response_model=list[JobSearchHit])
def search_jobs(
    db: DbSession,
    embedder: Annotated[Embedder, Depends(get_embedder)],
    cache: CacheDep,
    response: Response,
    q: Annotated[
        str, Query(min_length=2, max_length=500, description="What you're looking for")
    ],
    limit: Annotated[int, Query(ge=1, le=50)] = 10,
) -> list[dict]:
    """Search open jobs by meaning, not just keywords: "python backend" also
    finds a "FastAPI Engineer" posting."""

    def load() -> list[dict]:
        service = JobService(db, CachedEmbedder(embedder, cache))
        return [
            JobSearchHit(job=JobRead.model_validate(job), score=score).model_dump(
                mode="json"
            )
            for job, score in service.search(q, limit=limit)
        ]

    digest = hashlib.sha256(q.strip().lower().encode()).hexdigest()
    hits, hit = cache.get_or_compute(
        cache.key(JOBS, "search", digest, limit), settings.cache_ttl_seconds, load
    )
    _mark(response, hit)
    return hits


# Declared after /search: otherwise "search" would be read as a {job_id}.
@router.get("/{job_id}", response_model=JobRead, responses=error(404, "Job not found"))
def get_job(
    job_id: int,
    db: DbSession,
    viewer: OptionalUser,
    cache: CacheDep,
    response: Response,
) -> Job | dict:
    if viewer is not None:  # a recruiter may be allowed to see a draft
        return JobService(db).get(job_id, viewer)

    def load() -> dict:
        return JobRead.model_validate(JobService(db).get(job_id, None)).model_dump(
            mode="json"
        )

    job, hit = cache.get_or_compute(
        cache.key(JOBS, "one", job_id), settings.cache_ttl_seconds, load
    )
    _mark(response, hit)
    return job


@router.post(
    "/{job_id}/close",
    response_model=JobCloseResult,
    responses={**AUTH_ERRORS, **error(404, "Job not found")},
)
def close_job(
    job_id: int, db: DbSession, user: CurrentRecruiter, cache: CacheDep
) -> JobCloseResult:
    job, rejected = JobService(db).close(job_id, user)
    cache.invalidate(JOBS)  # after the commit: cached lists must drop this job
    return JobCloseResult(
        job=JobRead.model_validate(job), rejected_applications=rejected
    )
