from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select, text
from sqlalchemy.orm import Session

from app.ai.embeddings import EMBEDDING_DIM, FakeEmbedder
from app.models import Job
from app.repositories.job_repository import JobRepository


@pytest.fixture
def jobs(recruiter: dict, make_job: Callable) -> dict[str, dict]:
    return {
        "python": make_job(
            recruiter,
            title="Python Backend Engineer",
            description="Build REST APIs with Python, FastAPI and PostgreSQL",
        ),
        "frontend": make_job(
            recruiter,
            title="Frontend Developer",
            description="Build user interfaces with React and TypeScript",
        ),
        "data": make_job(
            recruiter,
            title="Data Engineer",
            description="Build data pipelines with Spark, Airflow and SQL",
        ),
        "closed": make_job(
            recruiter,
            title="Python Developer",
            description="Python FastAPI PostgreSQL REST APIs",
            status="closed",
        ),
        "draft": make_job(
            recruiter,
            title="Python Platform Engineer",
            description="Python FastAPI PostgreSQL",
            status="draft",
        ),
    }


def search(client: TestClient, q: str, **params: object):
    return client.get("/jobs/search", params={"q": q, **params})


def test_the_closest_job_ranks_first(client: TestClient, jobs: dict) -> None:
    response = search(client, "python fastapi postgresql apis")

    assert response.status_code == 200, response.text
    hits = response.json()
    assert hits[0]["job"]["id"] == jobs["python"]["id"]
    scores = [hit["score"] for hit in hits]
    assert scores == sorted(scores, reverse=True)
    assert all(-1 <= score <= 1 for score in scores)


def test_only_open_jobs_are_searchable(client: TestClient, jobs: dict) -> None:
    ids = {hit["job"]["id"] for hit in search(client, "python fastapi").json()}

    assert jobs["closed"]["id"] not in ids
    assert jobs["draft"]["id"] not in ids
    assert ids == {jobs["python"]["id"], jobs["frontend"]["id"], jobs["data"]["id"]}


def test_limit_caps_the_number_of_results(client: TestClient, jobs: dict) -> None:
    assert len(search(client, "engineer", limit=2).json()) == 2


@pytest.mark.parametrize(
    "params", [{"q": "x"}, {"q": "python", "limit": 0}, {"q": "python", "limit": 51}]
)
def test_invalid_queries_are_rejected(client: TestClient, params: dict) -> None:
    assert client.get("/jobs/search", params=params).status_code == 422


def test_search_is_public(client: TestClient, jobs: dict) -> None:
    assert search(client, "react").status_code == 200  # no Authorization header


def test_new_jobs_are_embedded_when_created(db: Session, jobs: dict) -> None:
    job = db.scalar(select(Job).where(Job.id == jobs["python"]["id"]))
    assert job is not None

    assert job.embedding is not None
    assert len(job.embedding) == EMBEDDING_DIM


def test_the_embedding_is_not_part_of_api_responses(
    client: TestClient, jobs: dict
) -> None:
    body = client.get(f"/jobs/{jobs['python']['id']}").json()

    assert "embedding" not in body


def test_jobs_without_an_embedding_are_skipped(
    client: TestClient, db: Session, jobs: dict
) -> None:
    job = db.get(Job, jobs["python"]["id"])
    assert job is not None
    job.embedding = None  # e.g. seeded data that hasn't been backfilled yet
    db.flush()

    ids = {hit["job"]["id"] for hit in search(client, "python").json()}

    assert jobs["python"]["id"] not in ids


def test_the_query_can_use_the_partial_hnsw_index(db: Session, jobs: dict) -> None:
    # Tiny test tables make a full scan cheaper, so forbid it and check that
    # Postgres *can* answer with the index: proof that the query's
    # status = 'open' matches the index's WHERE clause.
    db.execute(text("SET LOCAL enable_seqscan = off"))
    vector = FakeEmbedder().embed_query("python")

    plan = (
        db.execute(
            text(
                "EXPLAIN SELECT id FROM jobs WHERE status = 'open' AND embedding IS NOT NULL "
                "ORDER BY embedding <=> CAST(:v AS vector) LIMIT 10"
            ),
            {"v": str(vector)},
        )
        .scalars()
        .all()
    )

    assert any("ix_jobs_embedding_hnsw_open" in line for line in plan), plan


def test_the_repository_sends_open_as_a_literal(db: Session, jobs: dict) -> None:
    # A bind parameter ($1) can't be matched to the partial index's
    # WHERE status = 'open' once Postgres switches to a generic plan.
    statements: list[str] = []

    def capture(conn, cursor, statement, *args: object) -> None:
        statements.append(statement)

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", capture)
    try:
        JobRepository(db).search_similar(FakeEmbedder().embed_query("python"), limit=5)
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    search_sql = next(s for s in statements if "<=>" in s)
    assert "status = 'open'" in search_sql  # a literal, not a bind parameter
