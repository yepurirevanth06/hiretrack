from collections.abc import Iterator

import psycopg.errors
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError

from app.core.config import settings
from app.core.security import hash_slots_per_worker
from app.db.capacity import ConnectionBudget, check_connection_budget, connection_budget
from app.db.session import get_db
from app.main import app
from tests.conftest import engine as test_engine


@pytest.mark.parametrize(
    ("cpus", "workers", "slots"),
    [(10, 1, 5), (10, 2, 2), (10, 4, 1), (10, 8, 1), (16, 2, 4), (None, 1, 1)],
)
def test_hashing_slots_are_shared_out_across_workers(
    cpus: int | None, workers: int, slots: int
) -> None:
    """Each worker taking "half the cores" would oversubscribe the CPU: 8
    workers x 5 slots = 40 hashes at once on 10 cores."""
    assert hash_slots_per_worker(cpus, workers) == slots


def test_a_pool_budget_that_fits() -> None:
    budget = ConnectionBudget(workers=4, per_worker=15, max_connections=100, reserved=3)
    assert budget.needed == 60
    assert budget.available == 87
    assert budget.fits


def test_a_pool_budget_that_does_not_fit_suggests_numbers_that_do() -> None:
    budget = ConnectionBudget(workers=8, per_worker=15, max_connections=100, reserved=3)
    assert budget.needed == 120
    assert not budget.fits
    assert "at most 10 per worker" in budget.advice()  # 87 // 8


def test_budget_reads_the_real_limits_from_postgres() -> None:
    budget = connection_budget(test_engine, workers=1, per_worker=15)
    assert budget.max_connections > 0
    assert budget.reserved >= 0


def test_startup_check_logs_an_error_when_pools_cannot_fit(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(settings, "web_concurrency", 1000)
    budget = check_connection_budget(test_engine)
    assert budget is not None and not budget.fits
    assert "don't fit in Postgres" in caplog.text


def test_startup_check_never_blocks_startup(caplog: pytest.LogCaptureFixture) -> None:
    unreachable = create_engine("postgresql+psycopg://nobody@127.0.0.1:1/nothing")
    assert check_connection_budget(unreachable) is None
    assert "could not check" in caplog.text


def failing_db(error: Exception):
    def override() -> Iterator[None]:
        raise OperationalError("connect", {}, error)
        yield  # pragma: no cover

    return override


@pytest.mark.parametrize(
    "error",
    [
        psycopg.errors.TooManyConnections("sorry, too many clients already"),
        # What psycopg actually raises when Postgres refuses at connect time:
        # a plain OperationalError with no SQLSTATE, only the message.
        psycopg.OperationalError(
            'connection failed: connection to server at "127.0.0.1", port 5432 failed: '
            "FATAL:  sorry, too many clients already"
        ),
    ],
)
def test_too_many_clients_is_a_503_not_a_500(
    client: TestClient, error: Exception
) -> None:
    app.dependency_overrides[get_db] = failing_db(error)
    response = client.get("/me/applications", headers={"Authorization": "Bearer x"})

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "overloaded"
    assert response.headers["Retry-After"] == "2"


def test_other_database_errors_stay_500s(client: TestClient) -> None:
    app.dependency_overrides[get_db] = failing_db(
        psycopg.OperationalError("disk is on fire")
    )
    with TestClient(app, raise_server_exceptions=False) as plain:
        response = plain.get("/me/applications", headers={"Authorization": "Bearer x"})
    assert response.status_code == 500
