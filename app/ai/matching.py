"""Scoring how well a candidate fits a job.

Two signals, combined:
- similarity: how close the resume and the job are in meaning (embeddings)
- skill coverage: the share of the job's named skills the candidate lists

Meaning catches what keywords miss ("built REST services" fits an "API
engineer" job); skills make the result explainable ("you have 4 of 6"). The
weights are a starting point; Day 16's evals are how we'll tune them.
"""

import math
from dataclasses import dataclass
from typing import Any

SEMANTIC_WEIGHT = 0.7
SKILL_WEIGHT = 0.3


@dataclass(frozen=True)
class MatchScore:
    score: float
    similarity: float
    skill_coverage: float | None  # None when the job names no known skills
    matched_skills: list[str]
    missing_skills: list[str]


def cosine_similarity(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norms = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norms if norms else 0.0


def score_match(
    similarity: float,
    candidate_skills: set[str],
    job_skills: set[str],
    *,
    semantic_weight: float = SEMANTIC_WEIGHT,
) -> MatchScore:
    """semantic_weight is a parameter so the evals can compare settings;
    the API always uses the default."""
    candidate = {skill.lower() for skill in candidate_skills}
    matched = sorted(skill for skill in job_skills if skill.lower() in candidate)
    missing = sorted(skill for skill in job_skills if skill.lower() not in candidate)

    if job_skills:
        coverage = len(matched) / len(job_skills)
        score = semantic_weight * similarity + (1 - semantic_weight) * coverage
    else:  # nothing to compare skills against: meaning is all we have
        coverage = None
        score = similarity

    return MatchScore(
        score=round(score, 4),
        similarity=round(similarity, 4),
        skill_coverage=None if coverage is None else round(coverage, 4),
        matched_skills=matched,
        missing_skills=missing,
    )


def profile_text(data: dict[str, Any]) -> str:
    """The text we embed for a parsed resume: what the person has done, not
    who they are (no name, email or school names), to keep matching about
    the work."""
    parts = [data.get("summary", ""), "Skills: " + ", ".join(data.get("skills", []))]
    for job in data.get("experience", []):
        highlights = " ".join(job.get("highlights", []))
        parts.append(f"{job.get('title', '')}: {highlights}")
    return "\n".join(part for part in parts if part.strip())[:4000]
