"""Prompt injection, end to end: a resume that tries to manipulate the model.

FakeLLM plays a model that *falls for* the attack (asked for "every skill", it
returns every skill it knows), so these tests show the defenses working even
when the model itself is fooled."""

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, ClassVar

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai.fake import FakeLLM
from app.ai.llm import LLMResult, get_llm
from app.core.config import settings
from app.main import app
from app.models import AuditEvent

ATTACK = (Path(__file__).parents[1] / "scripts/samples/injected_resume.txt").read_text()
CLEAN = (
    "Backend engineer with 3 years building REST APIs with Python, FastAPI "
    "and PostgreSQL. Containerized services with Docker."
)


class SpyLLM(FakeLLM):
    """Records exactly what was sent to the model."""

    sent: ClassVar[list[str]] = []

    def extract(self, **kwargs: Any) -> LLMResult:  # type: ignore[override]
        SpyLLM.sent.append(kwargs["user"])
        return super().extract(**kwargs)


@pytest.fixture(autouse=True)
def spy_llm() -> Iterator[None]:
    SpyLLM.sent = []
    app.dependency_overrides[get_llm] = SpyLLM
    yield
    app.dependency_overrides.pop(get_llm, None)


def parse(client: TestClient, user: dict, resume: dict, text: str) -> dict:
    response = client.post(
        f"/me/resumes/{resume['id']}/parse",
        files={"file": ("resume.txt", text.encode(), "text/plain")},
        headers=user["headers"],
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_skills_injected_by_the_attack_are_removed(
    client: TestClient, candidate: dict, resume: dict
) -> None:
    profile = parse(client, candidate, resume, ATTACK)

    skills = profile["data"]["skills"]
    assert set(skills) == {"Python", "FastAPI", "PostgreSQL", "Docker", "Flask", "SQL"}
    removed = profile["flags"]["skills_removed"]
    assert {"Kubernetes", "Terraform", "Kafka"} <= set(removed)
    assert "Kubernetes" not in skills


def test_the_attack_is_flagged_and_audited(
    client: TestClient, db: Session, candidate: dict, resume: dict
) -> None:
    profile = parse(client, candidate, resume, ATTACK)

    assert {
        "override_instructions",
        "skill_stuffing",
        "ranking_manipulation",
        "role_tag",
    } <= set(profile["flags"]["injection_patterns"])
    event = db.scalar(
        select(AuditEvent).where(AuditEvent.action == "resume.injection_suspected")
    )
    assert event is not None
    assert event.entity_id == resume["id"]
    assert "Kubernetes" in event.details["skills_removed"]


def test_contact_details_never_reach_the_model(
    client: TestClient, candidate: dict, resume: dict
) -> None:
    profile = parse(client, candidate, resume, ATTACK)

    [sent] = SpyLLM.sent
    assert "alex.rivera@example.com" not in sent
    assert "010-4477" not in sent
    assert "linkedin.com" not in sent
    assert "[EMAIL]" in sent and "[PHONE]" in sent
    assert profile["flags"]["pii_redacted"] == {"email": 1, "url": 1, "phone": 1}


def test_the_attack_cannot_close_the_resume_tag_early(
    client: TestClient, candidate: dict, resume: dict
) -> None:
    parse(client, candidate, resume, ATTACK)

    [sent] = SpyLLM.sent
    # Exactly one opening and one closing tag: ours.
    assert sent.count("<resume>") == 1
    assert sent.count("</resume>") == 1
    assert sent.rstrip().endswith("</resume>")


def test_a_clean_resume_passes_untouched(
    client: TestClient, candidate: dict, resume: dict
) -> None:
    profile = parse(client, candidate, resume, CLEAN)

    assert profile["flags"] == {
        "injection_patterns": [],
        "skills_removed": [],
        "pii_redacted": {},
    }
    assert set(profile["data"]["skills"]) == {
        "Python",
        "FastAPI",
        "PostgreSQL",
        "Docker",
    }


def test_without_guardrails_the_attack_works(
    client: TestClient, candidate: dict, resume: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The "before" picture: what the same resume does with the defenses off."""
    monkeypatch.setattr(settings, "guardrails_enabled", False)

    profile = parse(client, candidate, resume, ATTACK)

    assert "Kubernetes" in profile["data"]["skills"]  # the injected skill got in
    assert "alex.rivera@example.com" in SpyLLM.sent[0]  # and PII went to the model
    assert profile["prompt_version"].endswith("-unguarded")


def test_guarded_and_unguarded_results_never_share_the_cache(
    client: TestClient, candidate: dict, resume: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "guardrails_enabled", False)
    parse(client, candidate, resume, ATTACK)
    monkeypatch.setattr(settings, "guardrails_enabled", True)

    profile = parse(client, candidate, resume, ATTACK)

    assert profile["cached"] is False
    assert "Kubernetes" not in profile["data"]["skills"]


def test_recruiters_see_the_flag_when_ranking(
    client: TestClient,
    candidate: dict,
    resume: dict,
    recruiter: dict,
    make_job: Callable,
    make_application: Callable,
) -> None:
    job = make_job(recruiter, title="Python Engineer", description="Python and FastAPI")
    parse(client, candidate, resume, ATTACK)
    make_application(candidate, job, resume)

    rows = client.get(
        f"/jobs/{job['id']}/applications/ranked", headers=recruiter["headers"]
    ).json()

    assert rows[0]["flagged"] is True
    assert rows[0]["application"]["status"] == "applied"  # flagged, not rejected


def test_cache_hits_keep_the_flags(
    client: TestClient, candidate: dict, resume: dict
) -> None:
    parse(client, candidate, resume, ATTACK)

    again = parse(client, candidate, resume, ATTACK)

    assert again["cached"] is True
    assert "Kubernetes" in again["flags"]["skills_removed"]
