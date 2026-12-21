import pytest

from app.ai.matching import (
    SEMANTIC_WEIGHT,
    SKILL_WEIGHT,
    cosine_similarity,
    profile_text,
    score_match,
)
from app.ai.skills import canonicalize, extract_skills


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("We use Postgres and k8s", {"PostgreSQL", "Kubernetes"}),
        ("Spring Boot services", {"Spring Boot"}),  # the longer name wins
        ("C++ and C# experience", {"C++", "C#"}),
        ("Strong CSS skills", {"CSS"}),  # no stray "C"
        ("Go and gRPC", {"Go", "gRPC"}),
        ("we go to the office on Fridays", set()),  # "go" the verb is not Go
        ("node.js, next.js and React.js", {"Node.js", "Next.js", "React"}),
        ("Build RESTful services", {"REST APIs"}),
    ],
)
def test_skills_are_found_in_free_text(text: str, expected: set[str]) -> None:
    assert extract_skills(text) == expected


def test_resume_skills_are_canonicalized_and_unknown_ones_kept() -> None:
    skills = canonicalize(
        ["postgresql", "Golang", "React.js", "Leadership", "Amazon Web Services"]
    )

    assert skills == {"PostgreSQL", "Go", "React", "Leadership", "AWS"}


def test_score_combines_meaning_and_skills() -> None:
    result = score_match(
        0.8, {"Python", "Docker"}, {"Python", "Docker", "Kubernetes", "AWS"}
    )

    assert result.skill_coverage == 0.5
    assert result.score == pytest.approx(SEMANTIC_WEIGHT * 0.8 + SKILL_WEIGHT * 0.5)
    assert result.matched_skills == ["Docker", "Python"]
    assert result.missing_skills == ["AWS", "Kubernetes"]


def test_skill_comparison_ignores_case() -> None:
    assert score_match(0.5, {"python"}, {"Python"}).matched_skills == ["Python"]


def test_with_no_known_job_skills_the_score_is_the_similarity() -> None:
    result = score_match(0.62, {"Python"}, set())

    assert result.score == 0.62
    assert result.skill_coverage is None


def test_cosine_similarity() -> None:
    assert cosine_similarity([1.0, 0.0], [1.0, 0.0]) == 1.0
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == 0.0
    assert cosine_similarity([0.0, 0.0], [1.0, 0.0]) == 0.0


def test_profile_text_is_about_the_work() -> None:
    text = profile_text(
        {
            "summary": "Backend engineer",
            "skills": ["Python", "FastAPI"],
            "experience": [{"title": "Engineer", "highlights": ["Built APIs"]}],
            "education": [{"institution": "Some University"}],
        }
    )

    assert text == "Backend engineer\nSkills: Python, FastAPI\nEngineer: Built APIs"
    assert "University" not in text  # education and personal details stay out
