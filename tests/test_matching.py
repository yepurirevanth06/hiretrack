from collections.abc import Callable, Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, undefer

from app.ai.embeddings import EMBEDDING_DIM
from app.ai.fake import FakeLLM
from app.ai.llm import get_llm
from app.main import app
from app.models import AuditEvent, ResumeProfile

PYTHON_RESUME = "Backend engineer, 3 years building REST APIs with Python, FastAPI, PostgreSQL and Docker."
REACT_RESUME = "Frontend developer, 2 years building interfaces with React and TypeScript for web apps."


@pytest.fixture(autouse=True)
def fake_llm() -> Iterator[None]:
    app.dependency_overrides[get_llm] = FakeLLM
    yield
    app.dependency_overrides.pop(get_llm, None)


@pytest.fixture
def jobs(recruiter: dict, make_job: Callable) -> dict[str, dict]:
    return {
        "python": make_job(
            recruiter,
            title="Python Backend Engineer",
            description="Build REST APIs with Python, FastAPI and PostgreSQL. Deploy with Docker and Kubernetes.",
        ),
        "frontend": make_job(
            recruiter,
            title="Frontend Developer",
            description="Build interfaces with React and TypeScript.",
        ),
        "closed": make_job(
            recruiter,
            title="Python Developer",
            description="Python FastAPI PostgreSQL Docker",
            status="closed",
        ),
    }


def parse(client: TestClient, user: dict, resume: dict, text: str) -> None:
    response = client.post(
        f"/me/resumes/{resume['id']}/parse",
        files={"file": ("resume.txt", text.encode(), "text/plain")},
        headers=user["headers"],
    )
    assert response.status_code == 200, response.text


def matches(client: TestClient, user: dict, resume: dict, **params: object):
    return client.get(
        "/me/job-matches",
        params={"resume_id": resume["id"], **params},
        headers=user["headers"],
    )


def test_parsing_also_stores_an_embedding(
    client: TestClient, db: Session, candidate: dict, resume: dict
) -> None:
    parse(client, candidate, resume, PYTHON_RESUME)

    profile = db.scalar(
        select(ResumeProfile)
        .where(ResumeProfile.resume_id == resume["id"])
        .options(undefer(ResumeProfile.embedding))
    )
    assert profile is not None and profile.embedding is not None
    assert len(profile.embedding) == EMBEDDING_DIM


def test_the_best_fitting_open_job_comes_first_with_an_explanation(
    client: TestClient, candidate: dict, resume: dict, jobs: dict
) -> None:
    parse(client, candidate, resume, PYTHON_RESUME)

    response = matches(client, candidate, resume)

    assert response.status_code == 200, response.text
    best = response.json()[0]
    assert best["job"]["id"] == jobs["python"]["id"]
    assert best["match"]["matched_skills"] == [
        "Docker",
        "FastAPI",
        "PostgreSQL",
        "Python",
    ]
    assert best["match"]["missing_skills"] == ["Kubernetes", "REST APIs"]
    assert best["match"]["skill_coverage"] == pytest.approx(4 / 6, abs=1e-3)
    scores = [m["match"]["score"] for m in response.json()]
    assert scores == sorted(scores, reverse=True)


def test_closed_jobs_are_never_recommended(
    client: TestClient, candidate: dict, resume: dict, jobs: dict
) -> None:
    parse(client, candidate, resume, PYTHON_RESUME)

    ids = {m["job"]["id"] for m in matches(client, candidate, resume).json()}

    assert jobs["closed"]["id"] not in ids


def test_limit_caps_the_results(
    client: TestClient, candidate: dict, resume: dict, jobs: dict
) -> None:
    parse(client, candidate, resume, PYTHON_RESUME)

    assert len(matches(client, candidate, resume, limit=1).json()) == 1


def test_an_unparsed_resume_returns_404(
    client: TestClient, candidate: dict, resume: dict, jobs: dict
) -> None:
    response = matches(client, candidate, resume)

    assert response.status_code == 404
    assert "parsed" in response.json()["error"]["message"]


def test_someone_elses_resume_returns_404(
    client: TestClient,
    candidate: dict,
    resume: dict,
    make_candidate: Callable,
    jobs: dict,
) -> None:
    parse(client, candidate, resume, PYTHON_RESUME)
    stranger = make_candidate("stranger")

    assert matches(client, stranger, resume).status_code == 404


def test_recruiters_cannot_use_candidate_matches(
    client: TestClient, recruiter: dict, resume: dict
) -> None:
    assert matches(client, recruiter, resume).status_code == 403


def test_profiles_parsed_before_embeddings_existed_still_match(
    client: TestClient, db: Session, candidate: dict, resume: dict, jobs: dict
) -> None:
    parse(client, candidate, resume, PYTHON_RESUME)
    profile = db.scalar(
        select(ResumeProfile).where(ResumeProfile.resume_id == resume["id"])
    )
    assert profile is not None
    profile.embedding = None
    db.flush()

    response = matches(client, candidate, resume)

    assert response.status_code == 200
    assert response.json()[0]["job"]["id"] == jobs["python"]["id"]


@pytest.fixture
def applicants(
    client: TestClient,
    jobs: dict,
    make_candidate: Callable,
    make_resume: Callable,
    make_application: Callable,
) -> dict[str, dict]:
    people = {}
    for name, text in (
        ("pydev", PYTHON_RESUME),
        ("reactdev", REACT_RESUME),
        ("unparsed", None),
    ):
        person = make_candidate(name)
        resume = make_resume(person)
        if text:
            parse(client, person, resume, text)
        people[name] = {
            "user": person,
            "id": make_application(person, jobs["python"], resume)["id"],
        }
    return people


def ranked(client: TestClient, user: dict, job: dict):
    return client.get(f"/jobs/{job['id']}/applications/ranked", headers=user["headers"])


def test_applicants_are_ranked_by_fit_and_unparsed_ones_come_last(
    client: TestClient, recruiter: dict, jobs: dict, applicants: dict
) -> None:
    response = ranked(client, recruiter, jobs["python"])

    assert response.status_code == 200, response.text
    order = [row["application"]["id"] for row in response.json()]
    assert order == [
        applicants["pydev"]["id"],
        applicants["reactdev"]["id"],
        applicants["unparsed"]["id"],
    ]
    assert response.json()[-1]["match"] is None
    assert response.json()[0]["match"]["matched_skills"] == [
        "Docker",
        "FastAPI",
        "PostgreSQL",
        "Python",
    ]


def test_withdrawn_applicants_are_left_out(
    client: TestClient, recruiter: dict, jobs: dict, applicants: dict
) -> None:
    pydev = applicants["pydev"]
    client.patch(
        f"/applications/{pydev['id']}/status",
        json={"status": "withdrawn"},
        headers=pydev["user"]["headers"],
    )

    ids = [
        row["application"]["id"]
        for row in ranked(client, recruiter, jobs["python"]).json()
    ]

    assert pydev["id"] not in ids


def test_ranking_changes_nothing(
    client: TestClient, db: Session, recruiter: dict, jobs: dict, applicants: dict
) -> None:
    before = db.scalars(select(AuditEvent.id)).all()

    rows = ranked(client, recruiter, jobs["python"]).json()

    assert {row["application"]["status"] for row in rows} == {"applied"}
    assert db.scalars(select(AuditEvent.id)).all() == before  # no decisions recorded


def test_only_the_jobs_company_can_rank_applicants(
    client: TestClient,
    jobs: dict,
    applicants: dict,
    make_recruiter: Callable,
    candidate: dict,
) -> None:
    other = make_recruiter("globex")

    assert ranked(client, other, jobs["python"]).status_code == 403
    assert ranked(client, candidate, jobs["python"]).status_code == 403
    assert (
        client.get(
            "/jobs/999999999/applications/ranked", headers=other["headers"]
        ).status_code
        == 404
    )
