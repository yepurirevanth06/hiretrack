from datetime import date
from typing import Any

import pytest

from app.ai.experience import total_years
from app.ai.fake import FakeLLM
from app.ai.llm import LLMResult
from app.ai.resume_parser import ParsedExperience, ParsedResume
from app.ai.resume_pipeline import prepare, run_model

TODAY = date(2026, 12, 1)


def job(start: str | None, end: str | None) -> ParsedExperience:
    return ParsedExperience(
        title="Engineer", company="Acme", start=start, end=end, highlights=[]
    )


@pytest.mark.parametrize(
    ("jobs", "expected"),
    [
        ([job("2019-01", "2024-01")], 5.0),
        ([job("2021-03", None)], 5.8),  # "present" runs to today
        ([job("2021-03", "Present")], 5.8),  # written out, any case
        ([job("2019", "2021")], 3.0),  # bare years: Jan 2019 to Dec 2021
        # Overlapping jobs count once: 2020-01..2023-01 covers 2021-2022 too.
        ([job("2020-01", "2023-01"), job("2021-01", "2022-01")], 3.0),
        # Separate jobs add up.
        ([job("2018-01", "2019-01"), job("2020-01", "2021-07")], 2.5),
        ([job("2025-06", "2031-01")], 1.5),  # end in the future: capped at today
    ],
)
def test_total_years(jobs: list[ParsedExperience], expected: float) -> None:
    assert total_years(jobs, TODAY) == expected


@pytest.mark.parametrize(
    "jobs",
    [
        [],
        [job(None, "2024-01")],  # no start date
        [job("sometime", "later")],  # unreadable dates
        [job("2027-01", None)],  # starts after today
        [job("2024-05", "2023-01")],  # ends before it starts
    ],
)
def test_no_usable_dates_returns_none(jobs: list[ParsedExperience]) -> None:
    assert total_years(jobs, TODAY) is None


def test_works_on_stored_profile_dicts_too() -> None:
    assert total_years([{"start": "2022-12", "end": None}], TODAY) == 4.0


class WrongMathLLM(FakeLLM):
    """A model that reads the dates right but adds them up wrong (or, not
    knowing today's date, gives up on "present")."""

    def extract(self, **kwargs: Any) -> LLMResult:  # type: ignore[override]
        output = ParsedResume(
            summary="",
            skills=[],
            total_years_experience=0.0,
            experience=[job("2021-03", None), job("2019-01", "2021-03")],
            education=[],
        )
        return LLMResult(output, "fake", 10, 10, 1)  # type: ignore[arg-type]


def test_the_models_own_number_is_ignored_when_dates_exist() -> None:
    outcome = run_model(
        WrongMathLLM(), prepare("resume text", guarded=True), today=TODAY
    )

    assert outcome.data.total_years_experience == 7.9  # 2019-01 to today


def test_the_models_number_is_the_fallback_without_dates() -> None:
    outcome = run_model(
        FakeLLM(), prepare("A backend engineer with 4 years of Python.", guarded=True)
    )

    assert outcome.data.total_years_experience == 4.0
