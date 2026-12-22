from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app.api.routes import applications, auth, candidates, companies, health, jobs, me
from app.core.config import settings
from app.core.exceptions import AppError, OverloadedError, RateLimitedError
from app.core.middleware import ConcurrencyLimit, add_security_headers

RETRY_AFTER_SECONDS = 2


app = FastAPI(title=settings.app_name)

app.middleware("http")(add_security_headers)
app.middleware("http")(
    ConcurrencyLimit(
        limit=settings.db_pool_size + settings.db_max_overflow,
        max_wait_seconds=settings.request_queue_seconds,
    )
)
# Only the listed origins may call the API from a browser. Tokens travel in the
# Authorization header, not cookies, so credentials mode stays off.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_methods=["GET", "POST", "PATCH"],
    allow_headers=["Authorization", "Content-Type"],
    max_age=600,
)


@app.exception_handler(AppError)
async def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
    headers = None
    if exc.status_code == 401:
        headers = {"WWW-Authenticate": "Bearer"}
    elif isinstance(exc, OverloadedError):
        headers = {"Retry-After": str(RETRY_AFTER_SECONDS)}
    elif isinstance(exc, RateLimitedError):
        headers = {
            **exc.decision.headers(),
            "Retry-After": str(exc.decision.retry_after_seconds),
        }
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message}},
        headers=headers,
    )


@app.exception_handler(PoolTimeoutError)
async def handle_pool_timeout(request: Request, exc: PoolTimeoutError) -> JSONResponse:
    """Every database connection was busy for db_pool_timeout seconds. That's
    overload, not a bug: answer 503 with Retry-After instead of a 500."""
    return JSONResponse(
        status_code=503,
        content={
            "error": {
                "code": "overloaded",
                "message": "The service is busy, please retry in a moment",
            }
        },
        headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
    )


app.include_router(health.router)
app.include_router(auth.router)
app.include_router(companies.router)
app.include_router(jobs.router)
app.include_router(candidates.router)
app.include_router(applications.router)
app.include_router(me.router)
