"""How the API behaves when it's busy: quick, honest 503s with Retry-After
instead of hanging, and slow work that never holds a database connection."""

import asyncio
import threading
from collections.abc import Iterator

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm import Session

from app.core import security
from app.core.config import settings
from app.core.middleware import ConcurrencyLimit
from app.db.session import get_db
from app.main import app
from tests.conftest import TEST_PASSWORD


def limited_app(limit: int, wait: float) -> FastAPI:
    demo = FastAPI()
    demo.middleware("http")(ConcurrencyLimit(limit=limit, max_wait_seconds=wait))

    @demo.get("/slow")
    async def slow() -> dict[str, str]:
        await asyncio.sleep(0.3)
        return {"ok": "yes"}

    @demo.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return demo


async def burst(demo: FastAPI, path: str, count: int) -> list[httpx.Response]:
    transport = httpx.ASGITransport(app=demo)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await asyncio.gather(*(client.get(path) for _ in range(count)))


def test_requests_beyond_the_limit_wait_their_turn() -> None:
    responses = asyncio.run(burst(limited_app(limit=2, wait=5), "/slow", 6))

    assert [r.status_code for r in responses] == [200] * 6  # queued, not rejected


def test_a_request_that_waits_too_long_gets_503_with_retry_after() -> None:
    responses = asyncio.run(burst(limited_app(limit=1, wait=0.05), "/slow", 3))

    codes = sorted(r.status_code for r in responses)
    assert codes == [200, 503, 503]
    rejected = next(r for r in responses if r.status_code == 503)
    assert rejected.headers["retry-after"] == "2"
    assert rejected.json()["error"]["code"] == "overloaded"


def test_the_health_check_is_never_queued() -> None:
    async def scenario() -> list[httpx.Response]:
        demo = limited_app(limit=1, wait=0.05)
        transport = httpx.ASGITransport(app=demo)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            return await asyncio.gather(client.get("/slow"), client.get("/health"))

    slow, health = asyncio.run(scenario())

    assert (slow.status_code, health.status_code) == (200, 200)


@pytest.fixture
def pool_exhausted(client: TestClient) -> Iterator[None]:
    def no_connections() -> Iterator[Session]:
        raise PoolTimeoutError("QueuePool limit of size 5 overflow 10 reached")
        yield  # pragma: no cover

    original = app.dependency_overrides[get_db]
    app.dependency_overrides[get_db] = no_connections
    yield
    app.dependency_overrides[get_db] = original


def test_an_exhausted_connection_pool_is_a_503_not_a_500(
    client: TestClient, pool_exhausted: None
) -> None:
    response = client.get("/jobs")

    assert response.status_code == 503
    assert response.headers["retry-after"] == "2"
    assert response.json()["error"]["code"] == "overloaded"


def test_sign_ins_beyond_the_hashing_slots_get_503(
    client: TestClient, candidate: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    busy = threading.BoundedSemaphore(1)
    busy.acquire()  # every slot taken
    monkeypatch.setattr(security, "_hash_slots", busy)
    monkeypatch.setattr(settings, "password_hash_wait_seconds", 0.01)

    response = client.post(
        "/auth/token", data={"username": candidate["email"], "password": TEST_PASSWORD}
    )

    assert response.status_code == 503
    assert response.headers["retry-after"] == "2"


def test_no_database_transaction_is_open_while_the_password_is_checked(
    client: TestClient, db: Session, candidate: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[bool] = []
    original = security.verify_password

    def spy(password: str, hashed: str | None) -> bool:
        seen.append(db.in_transaction())
        return original(password, hashed)

    monkeypatch.setattr("app.services.auth_service.verify_password", spy)

    response = client.post(
        "/auth/token", data={"username": candidate["email"], "password": TEST_PASSWORD}
    )

    assert response.status_code == 200
    assert seen == [False]
