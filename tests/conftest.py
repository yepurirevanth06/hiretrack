import uuid
from collections.abc import Callable, Iterator
from email.message import EmailMessage
from typing import Any

import boto3
import fakeredis
import pytest
from botocore.config import Config
from fastapi.testclient import TestClient
from moto import mock_aws
from pwdlib import PasswordHash
from pwdlib.hashers.argon2 import Argon2Hasher
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

import app.models
from app.ai.embeddings import FakeEmbedder, get_embedder
from app.ai.fake import FakeLLM
from app.ai.llm import get_llm
from app.core import security
from app.core.cache import Cache, get_cache
from app.core.config import settings
from app.core.rate_limit import RateLimiter, get_rate_limiter
from app.core.security import create_access_token
from app.db.base import Base
from app.db.session import get_db
from app.db.tenant import BYPASS_KEY, TENANT_KEY, reapply
from app.main import app
from app.models import Task
from app.storage import ObjectStorage, get_storage
from app.tasks.handlers import TaskDeps
from app.worker import process_next

# Argon2 is deliberately slow. Tests use the cheapest valid settings so the
# suite stays fast. Never do this outside tests.
security.password_hasher = PasswordHash(
    (Argon2Hasher(time_cost=1, memory_cost=8, parallelism=1),)
)

TEST_PASSWORD = "correct-horse-battery"
TEST_DATABASE_URL = make_url(settings.database_url).set(database="hiretrack_test")
engine = create_engine(TEST_DATABASE_URL)


@pytest.fixture(scope="session", autouse=True)
def create_schema() -> Iterator[None]:
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    yield
    Base.metadata.drop_all(engine)


@pytest.fixture
def db() -> Iterator[Session]:
    connection = engine.connect()
    transaction = connection.begin()
    session = Session(
        bind=connection,
        join_transaction_mode="create_savepoint",
        expire_on_commit=False,
    )
    # Test code reads the database as the superuser, so assertions can see
    # every row. Requests made through `client` run under RLS, like production.
    session.info[BYPASS_KEY] = True
    yield session
    session.close()
    transaction.rollback()
    connection.close()


@pytest.fixture(scope="session")
def s3_client() -> Iterator[Any]:
    """An in-memory S3 (moto), started once: starting it per test is slow."""
    with mock_aws():
        yield boto3.client(
            "s3",
            region_name="us-east-1",
            aws_access_key_id="test",
            aws_secret_access_key="test",
            config=Config(signature_version="s3v4"),  # what production signs with
        )


@pytest.fixture
def storage(s3_client: Any) -> ObjectStorage:
    """A fresh, empty bucket for every test."""
    bucket = f"test-{uuid.uuid4().hex[:12]}"
    s3_client.create_bucket(Bucket=bucket)
    return ObjectStorage(s3_client, bucket)


@pytest.fixture
def client(db: Session, storage: ObjectStorage) -> Iterator[TestClient]:
    def override_get_db() -> Iterator[Session]:
        db.info[BYPASS_KEY] = False
        reapply(db)
        try:
            yield db
        finally:
            # Like the real get_db: whatever a request didn't commit, even when
            # it fails with an error, is thrown away.
            db.rollback()
            db.info.pop(TENANT_KEY, None)
            db.info[BYPASS_KEY] = True

    app.dependency_overrides[get_db] = override_get_db
    # Never download the real embedding model in tests.
    app.dependency_overrides[get_embedder] = FakeEmbedder
    # A fresh in-memory Redis per test, so cached data never leaks between tests.
    fake_cache = Cache(fakeredis.FakeRedis())
    app.dependency_overrides[get_cache] = lambda: fake_cache
    # Rate limits are on in tests, with their real settings, on their own fake
    # Redis (with Lua, which the limiter needs), fresh for every test.
    fake_limiter = RateLimiter(fakeredis.FakeRedis())
    app.dependency_overrides[get_rate_limiter] = lambda: fake_limiter
    app.dependency_overrides[get_storage] = lambda: storage
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


class FakeMailer:
    """Collects emails instead of sending them."""

    def __init__(self) -> None:
        self.sent: list[EmailMessage] = []

    def send(self, message: EmailMessage) -> None:
        self.sent.append(message)


@pytest.fixture
def mailbox() -> FakeMailer:
    return FakeMailer()


@pytest.fixture
def run_tasks(db: Session, mailbox: FakeMailer) -> Callable[[], list[Task]]:
    """Plays the background worker: runs every task that's due, in the test's
    transaction, with whatever LLM the test installed. Returns the tasks run."""

    def run() -> list[Task]:
        deps = TaskDeps(
            llm=app.dependency_overrides.get(get_llm, FakeLLM),
            embedder=FakeEmbedder,
            storage=app.dependency_overrides[get_storage],
            mailer=lambda: mailbox,
        )
        processed = []
        db.info[BYPASS_KEY] = False  # the worker runs under RLS, like requests
        try:
            while (task := process_next(db, "test-worker", deps)) is not None:
                processed.append(task)
        finally:
            db.rollback()
            db.info.pop(TENANT_KEY, None)
            db.info[BYPASS_KEY] = True
        return processed

    return run


@pytest.fixture
def parse(run_tasks: Callable[[], list[Task]]) -> Callable[..., dict[str, Any]]:
    """Upload a resume for parsing, let the worker run, return the profile."""

    def _parse(
        client: TestClient, user: dict[str, Any], resume: dict[str, Any], text: str
    ) -> dict[str, Any]:
        response = client.post(
            f"/me/resumes/{resume['id']}/parse",
            files={"file": ("resume.txt", text.encode(), "text/plain")},
            headers=user["headers"],
        )
        assert response.status_code == 202, response.text
        # Other tasks (notification emails) may run too; this is about parsing.
        [task] = [t for t in run_tasks() if t.kind == "parse_resume"]
        assert task.status == "succeeded", task.last_error
        profile = client.get(
            f"/me/resumes/{resume['id']}/profile", headers=user["headers"]
        )
        assert profile.status_code == 200, profile.text
        # Whether the cache answered is recorded on the task.
        return {**profile.json(), "cached": task.result["cached"]}

    return _parse


def auth_headers(user: dict[str, Any]) -> dict[str, str]:
    token = create_access_token(user["id"], user["role"])
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def make_recruiter(client: TestClient) -> Callable[..., dict[str, Any]]:
    def _make(slug: str = "acme-corp") -> dict[str, Any]:
        response = client.post(
            "/auth/register/company",
            json={
                "company_name": slug.replace("-", " ").title(),
                "company_slug": slug,
                "email": f"recruiter@{slug}.com",
                "password": TEST_PASSWORD,
            },
        )
        assert response.status_code == 201, response.text
        user = response.json()
        return {**user, "headers": auth_headers(user)}

    return _make


@pytest.fixture
def make_candidate(client: TestClient) -> Callable[..., dict[str, Any]]:
    def _make(name: str = "x") -> dict[str, Any]:
        response = client.post(
            "/auth/register/candidate",
            json={
                "email": f"{name}@example.com",
                "password": TEST_PASSWORD,
                "full_name": f"Candidate {name}",
            },
        )
        assert response.status_code == 201, response.text
        user = response.json()
        return {**user, "headers": auth_headers(user)}

    return _make


@pytest.fixture
def make_job(client: TestClient) -> Callable[..., dict[str, Any]]:
    def _make(recruiter: dict[str, Any], **overrides: Any) -> dict[str, Any]:
        payload = {
            "title": "Backend Engineer",
            "description": "Build APIs with Python",
            "location": "Remote",
            "employment_type": "full_time",
            "status": "open",
        }
        payload.update(overrides)
        response = client.post(
            f"/companies/{recruiter['company_id']}/jobs",
            json=payload,
            headers=recruiter["headers"],
        )
        assert response.status_code == 201, response.text
        return response.json()

    return _make


@pytest.fixture
def make_resume(client: TestClient) -> Callable[..., dict[str, Any]]:
    def _make(
        candidate: dict[str, Any], name: str = "Backend Resume v1", file_hash: str = "a" * 64
    ) -> dict[str, Any]:
        response = client.post(
            "/me/resumes",
            json={
                "name": name,
                "file_key": f"resumes/{candidate['candidate_id']}/{file_hash[:8]}.pdf",
                "file_hash": file_hash,
            },
            headers=candidate["headers"],
        )
        assert response.status_code == 201, response.text
        return response.json()

    return _make


@pytest.fixture
def make_application(client: TestClient) -> Callable[..., dict[str, Any]]:
    def _make(
        candidate: dict[str, Any], job: dict[str, Any], resume: dict[str, Any]
    ) -> dict[str, Any]:
        response = client.post(
            f"/jobs/{job['id']}/applications",
            json={"resume_id": resume["id"]},
            headers=candidate["headers"],
        )
        assert response.status_code == 201, response.text
        return response.json()

    return _make


@pytest.fixture
def recruiter(make_recruiter: Callable[..., dict[str, Any]]) -> dict[str, Any]:
    return make_recruiter("acme-corp")


@pytest.fixture
def open_job(
    make_job: Callable[..., dict[str, Any]], recruiter: dict[str, Any]
) -> dict[str, Any]:
    return make_job(recruiter)


@pytest.fixture
def candidate(make_candidate: Callable[..., dict[str, Any]]) -> dict[str, Any]:
    return make_candidate("x")


@pytest.fixture
def resume(
    make_resume: Callable[..., dict[str, Any]], candidate: dict[str, Any]
) -> dict[str, Any]:
    return make_resume(candidate)


@pytest.fixture
def application(
    make_application: Callable[..., dict[str, Any]],
    candidate: dict[str, Any],
    open_job: dict[str, Any],
    resume: dict[str, Any],
) -> dict[str, Any]:
    return make_application(candidate, open_job, resume)


@pytest.fixture
def query_counter(db: Session) -> Iterator[dict[str, int]]:
    from sqlalchemy import event

    counter = {"selects": 0}

    def count_selects(conn, cursor, statement, parameters, context, executemany) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            counter["selects"] += 1

    event.listen(engine, "before_cursor_execute", count_selects)
    yield counter
    event.remove(engine, "before_cursor_execute", count_selects)
