import asyncio
from collections.abc import Awaitable, Callable

from fastapi import Request, Response
from fastapi.responses import JSONResponse

# Swagger UI loads scripts and styles from a CDN, so the strict policy below
# would break it. Everything else is pure JSON and needs nothing at all.
DOCS_PATHS = ("/docs", "/redoc", "/openapi.json")

SECURITY_HEADERS = {
    # Don't let the browser guess a different content type (MIME sniffing).
    "X-Content-Type-Options": "nosniff",
    # Never render the API inside a frame on another site (clickjacking).
    "X-Frame-Options": "DENY",
    # Don't send our URLs (which may contain ids) to other sites.
    "Referrer-Policy": "no-referrer",
    # Responses contain personal data: don't keep them in shared caches.
    "Cache-Control": "no-store",
    # Once a browser has seen HTTPS, it must keep using HTTPS for 2 years.
    "Strict-Transport-Security": "max-age=63072000; includeSubDomains",
}
API_CSP = "default-src 'none'; frame-ancestors 'none'"


async def add_security_headers(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    response = await call_next(request)
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    if not request.url.path.startswith(DOCS_PATHS):
        response.headers.setdefault("Content-Security-Policy", API_CSP)
    return response


class ConcurrencyLimit:
    """Admission control: at most `limit` requests in flight at once.

    Each request needs a database connection, and a sync endpoint also needs a
    worker thread to run and another to serialize its response. When more
    requests start than there are connections, finished requests can end up
    holding connections while waiting for a thread, and threads holding
    nothing but a wait for a connection: a deadlock that only the pool timeout
    breaks (found by the Day 17 load test). Capping requests in flight at the
    pool size keeps every admitted request able to finish. The rest wait here,
    on the event loop, holding no thread and no connection, and get a 503 with
    Retry-After if the wait is too long.
    """

    def __init__(self, limit: int, max_wait_seconds: float) -> None:
        self.semaphore = asyncio.Semaphore(limit)
        self.max_wait_seconds = max_wait_seconds

    async def __call__(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.url.path == "/health":  # never queue the health check
            return await call_next(request)
        try:
            async with asyncio.timeout(self.max_wait_seconds):
                await self.semaphore.acquire()
        except TimeoutError:
            return JSONResponse(
                status_code=503,
                content={
                    "error": {
                        "code": "overloaded",
                        "message": "The service is busy, please retry in a moment",
                    }
                },
                headers={"Retry-After": "2"},
            )
        try:
            return await call_next(request)
        finally:
            self.semaphore.release()
