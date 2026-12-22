import threading
from collections.abc import Callable, Iterator
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.orm import Session, sessionmaker

from app import worker
from app.ai.fake import FakeLLM
from app.ai.llm import LLMResult, get_llm
from app.core.config import settings
from app.core.exceptions import AIUnavailableError
from app.main import app
from app.models import Resume, ResumeProfile, Task, User
from app.models.enums import UserRole
from app.tasks import queue
from tests.conftest import engine
from tests.test_resume_parsing import RESUME_TEXT

Run = Callable[[], list[Task]]


class DownLLM(FakeLLM):
    def extract(self, **kwargs: Any) -> LLMResult:  # type: ignore[override]
        raise AIUnavailableError("AI provider is unreachable")


@pytest.fixture
def llm_down() -> Iterator[None]:
    app.dependency_overrides[get_llm] = DownLLM
    yield
    app.dependency_overrides.pop(get_llm, None)


def upload(client: TestClient, user: dict, resume_id: int, **headers: str):
    return client.post(
        f"/me/resumes/{resume_id}/parse",
        files={"file": ("resume.txt", RESUME_TEXT.encode(), "text/plain")},
        headers={**user["headers"], **headers},
    )


def make_due(db: Session, task: Task) -> None:
    """Skip the backoff wait. (Inside a test, Postgres's now() is the start of
    the test's transaction, so we move run_at back instead of waiting.)"""
    db.execute(
        update(Task)
        .where(Task.id == task.id)
        .values(run_at=func.now() - timedelta(seconds=1))
    )
    db.commit()


# --- The API ---------------------------------------------------------------


def test_upload_returns_202_with_a_task_to_poll(
    client: TestClient, candidate: dict, resume: dict, run_tasks: Run
) -> None:
    response = upload(client, candidate, resume["id"])

    assert response.status_code == 202
    task = response.json()
    assert task["status"] == "queued"
    assert response.headers["Location"] == f"/tasks/{task['id']}"

    run_tasks()
    done = client.get(f"/tasks/{task['id']}", headers=candidate["headers"]).json()
    assert done["status"] == "succeeded"
    assert done["attempts"] == 1
    assert done["result"]["resume_id"] == resume["id"]
    assert done["finished_at"] is not None


def test_other_users_tasks_look_missing(
    client: TestClient, candidate: dict, resume: dict, make_candidate: Callable
) -> None:
    task = upload(client, candidate, resume["id"]).json()
    stranger = make_candidate("stranger")

    assert (
        client.get(f"/tasks/{task['id']}", headers=stranger["headers"]).status_code
        == 404
    )
    assert client.get("/tasks/999999", headers=candidate["headers"]).status_code == 404


def test_the_same_idempotency_key_returns_the_same_task(
    client: TestClient, db: Session, candidate: dict, resume: dict
) -> None:
    """A client whose request timed out can safely send it again."""
    first = upload(client, candidate, resume["id"], **{"Idempotency-Key": "upload-1"})
    retry = upload(client, candidate, resume["id"], **{"Idempotency-Key": "upload-1"})
    other = upload(client, candidate, resume["id"], **{"Idempotency-Key": "upload-2"})

    assert first.json()["id"] == retry.json()["id"]
    assert other.json()["id"] != first.json()["id"]
    assert db.scalar(select(func.count()).select_from(Task)) == 2


def test_resume_text_is_deleted_from_the_task_once_parsed(
    client: TestClient, db: Session, candidate: dict, resume: dict, run_tasks: Run
) -> None:
    upload(client, candidate, resume["id"])
    [task] = run_tasks()

    db.refresh(task)
    assert task.payload == {"resume_id": resume["id"]}


# --- Retries, backoff and the dead-letter state ----------------------------


def test_a_failed_attempt_is_retried_and_then_succeeds(
    client: TestClient, db: Session, candidate: dict, resume: dict, run_tasks: Run
) -> None:
    upload(client, candidate, resume["id"])
    app.dependency_overrides[get_llm] = DownLLM
    [task] = run_tasks()
    app.dependency_overrides.pop(get_llm)
    assert (task.status, task.attempts) == ("queued", 1)

    assert run_tasks() == []  # still waiting out its backoff
    make_due(db, task)
    [task] = run_tasks()

    assert (task.status, task.attempts) == ("succeeded", 2)
    assert task.last_error is None
    assert db.scalar(select(ResumeProfile)) is not None


def test_after_max_attempts_the_task_is_dead_and_can_be_redriven(
    client: TestClient,
    db: Session,
    candidate: dict,
    resume: dict,
    run_tasks: Run,
    llm_down: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "task_max_attempts", 3)
    upload(client, candidate, resume["id"])

    for attempt in range(1, 4):
        [task] = run_tasks()
        assert task.attempts == attempt
        make_due(db, task)

    assert task.status == "dead"
    assert "AIUnavailableError" in task.last_error
    assert run_tasks() == []  # dead tasks are never picked up again
    assert "text" in task.payload  # kept, so it can be retried after a fix

    app.dependency_overrides.pop(get_llm)  # the provider is back
    assert queue.retry_dead(db) == 1
    [task] = run_tasks()
    assert (task.status, task.attempts) == ("succeeded", 1)


def test_failures_retrying_cannot_fix_go_straight_to_dead(
    client: TestClient, db: Session, candidate: dict, resume: dict, run_tasks: Run
) -> None:
    upload(client, candidate, resume["id"])
    # The candidate deletes the resume while the task waits in the queue.
    db.execute(
        update(Resume).where(Resume.id == resume["id"]).values(deleted_at=func.now())
    )
    db.commit()

    [task] = run_tasks()

    assert (task.status, task.attempts) == ("dead", 1)
    assert "not found" in task.last_error


def test_unknown_task_kinds_are_dead_lettered(
    db: Session, candidate: dict, run_tasks: Run
) -> None:
    queue.enqueue(db, kind="no_such_kind", payload={}, user_id=candidate["id"])
    db.commit()

    [task] = run_tasks()

    assert task.status == "dead"
    assert "no handler" in task.last_error


def test_backoff_grows_exponentially_with_a_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.tasks.queue.random.uniform", lambda low, high: high)
    monkeypatch.setattr(settings, "task_backoff_base_seconds", 5.0)
    monkeypatch.setattr(settings, "task_backoff_max_seconds", 600.0)

    assert [queue.backoff_seconds(n) for n in (1, 2, 3, 4)] == [5, 10, 20, 40]
    assert queue.backoff_seconds(20) == 600  # capped


def test_backoff_is_randomized_so_retries_spread_out() -> None:
    waits = {round(queue.backoff_seconds(3), 3) for _ in range(20)}
    assert len(waits) > 1
    assert all(0 <= wait <= settings.task_backoff_base_seconds * 4 for wait in waits)


# --- Crashed workers and leases -------------------------------------------


def test_a_crashed_workers_task_is_picked_up_when_its_lease_expires(
    client: TestClient, db: Session, candidate: dict, resume: dict, run_tasks: Run
) -> None:
    upload(client, candidate, resume["id"])
    crashed = queue.claim(db, "worker-that-dies")  # claims, then never reports back
    assert crashed is not None
    assert run_tasks() == []  # the lease still holds

    db.execute(update(Task).values(locked_until=func.now() - timedelta(seconds=1)))
    db.commit()
    [task] = run_tasks()

    assert (task.status, task.attempts) == ("succeeded", 2)


def test_a_worker_that_lost_its_lease_cannot_overwrite_the_result(
    client: TestClient, db: Session, candidate: dict, resume: dict, run_tasks: Run
) -> None:
    upload(client, candidate, resume["id"])
    slow = queue.claim(db, "slow-worker")
    assert slow is not None
    db.execute(update(Task).values(locked_until=func.now() - timedelta(seconds=1)))
    db.commit()
    [task] = run_tasks()  # another worker takes over and finishes

    queue.complete(db, slow, "slow-worker", {"stale": True})  # the slow one wakes up
    queue.fail(db, slow, "slow-worker", "late failure", retryable=True)

    db.refresh(task)
    assert task.status == "succeeded"
    assert "stale" not in task.result


def test_a_task_that_kills_its_worker_every_time_ends_up_dead(
    client: TestClient, db: Session, candidate: dict, resume: dict, run_tasks: Run
) -> None:
    """A poison message: without counting crashed attempts, it would be
    claimed, crash the worker, expire and be claimed again forever."""
    upload(client, candidate, resume["id"])
    for _ in range(settings.task_max_attempts):
        assert queue.claim(db, "doomed-worker") is not None
        db.execute(update(Task).values(locked_until=func.now() - timedelta(seconds=1)))
        db.commit()

    assert run_tasks() == []
    task = db.scalar(select(Task))
    assert task is not None
    db.refresh(task)
    assert task.status == "dead"
    assert "stopped responding" in task.last_error


# --- Many workers at once --------------------------------------------------


def test_concurrent_workers_never_claim_the_same_task() -> None:
    """FOR UPDATE SKIP LOCKED, for real: separate connections, committed rows."""
    with engine.begin() as connection:
        user_id = connection.execute(
            insert(User)
            .values(
                email="queue-test@example.com", password_hash="x", role=UserRole.ADMIN
            )
            .returning(User.id)
        ).scalar_one()
        connection.execute(
            insert(Task),
            [
                {
                    "kind": "noop",
                    "payload": {},
                    "user_id": user_id,
                    "max_attempts": 5,
                    "status": "queued",
                    "attempts": 0,
                }
                for _ in range(40)
            ],
        )
    claimed: list[int] = []
    lock = threading.Lock()
    start = threading.Barrier(8)
    make_session = sessionmaker(engine)

    def drain(name: str) -> None:
        start.wait()
        with make_session() as db:
            while (task := queue.claim(db, name)) is not None:
                with lock:
                    claimed.append(task.id)

    try:
        threads = [threading.Thread(target=drain, args=(f"w{i}",)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    finally:
        with engine.begin() as connection:
            connection.execute(delete(User).where(User.id == user_id))  # cascades

    assert len(claimed) == 40
    assert len(set(claimed)) == 40  # nobody got a task twice


# --- The worker process ----------------------------------------------------


def test_the_worker_loop_stops_gracefully(monkeypatch: pytest.MonkeyPatch) -> None:
    w = worker.Worker()
    calls = []

    def fake_process(db: Session, worker_id: str, deps: Any) -> None:
        calls.append(worker_id)
        w.stop()  # as if SIGTERM arrived during a task

    monkeypatch.setattr(worker, "SessionLocal", sessionmaker(engine))
    monkeypatch.setattr(worker, "process_next", fake_process)
    monkeypatch.setattr(worker.signal, "signal", lambda *args: None)

    w.run()  # returns instead of looping forever

    assert calls == [w.id]


def test_worker_commands_show_stats_and_redrive(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(worker, "SessionLocal", sessionmaker(engine))
    for command, expected in (("stats", "no tasks yet"), ("retry-dead", "requeued 0")):
        monkeypatch.setattr("sys.argv", ["app.worker", command])
        worker.main()
        assert expected in capsys.readouterr().out
