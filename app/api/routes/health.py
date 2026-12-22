from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.api.deps import DbSession
from app.core.cache import Cache, get_cache
from app.core.exceptions import ServiceUnavailableError
from app.schemas.error import ErrorResponse

router = APIRouter(tags=["health"])


@router.get(
    "/health",
    responses={503: {"model": ErrorResponse, "description": "Database unavailable"}},
)
def health(db: DbSession, cache: Annotated[Cache, Depends(get_cache)]):
    try:
        db.execute(text("SELECT 1"))
    except OperationalError as exc:
        raise ServiceUnavailableError("Database is unavailable") from exc
    # The cache is optional: reported, but never a reason to fail the check.
    return {
        "status": "ok",
        "database": "ok",
        "cache": "ok" if cache.ping() else "unavailable",
    }
