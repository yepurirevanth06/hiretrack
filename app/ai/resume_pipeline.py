"""The resume parsing pipeline without any database: text in, checked
structured data out. The API service and the evals both run exactly this, so
what the evals measure is what production does."""

from dataclasses import dataclass
from datetime import date
from typing import Any

from app.ai.guardrails import (
    evidence_text,
    ground_skills,
    neutralize,
    redact_pii,
    scan_for_injection,
)
from app.ai.llm import LLMClient
from app.ai.resume_parser import (
    PROMPT_VERSION,
    SYSTEM_PROMPT,
    ParsedResume,
    ResumeData,
    build_user_message,
    normalize,
    text_hash,
)


@dataclass(frozen=True)
class PreparedResume:
    llm_text: str  # what the model will see
    version: str  # prompt version, part of the cache key
    guarded: bool
    injection_patterns: list[str]
    pii_redacted: dict[str, int]

    @property
    def digest(self) -> str:
        return text_hash(self.llm_text)


@dataclass(frozen=True)
class ParseOutcome:
    data: ResumeData
    skills_removed: list[str]
    input_tokens: int
    output_tokens: int
    latency_ms: int


def prepare(text: str, *, guarded: bool) -> PreparedResume:
    """Layers 1 and 2 (see app/ai/guardrails.py): detect, then contain."""
    if not guarded:
        return PreparedResume(text, f"{PROMPT_VERSION}-unguarded", False, [], {})
    llm_text, pii = redact_pii(neutralize(text))
    return PreparedResume(
        llm_text=llm_text,
        version=PROMPT_VERSION,
        guarded=True,
        injection_patterns=scan_for_injection(text).patterns,
        pii_redacted=pii,
    )


def run_model(
    llm: LLMClient, prepared: PreparedResume, *, today: date | None = None
) -> ParseOutcome:
    """today is for the evals: a fixed date keeps "to present" reproducible."""
    result = llm.extract(
        system=SYSTEM_PROMPT,
        user=build_user_message(prepared.llm_text),
        schema=ParsedResume,
    )
    data = normalize(result.output, today)

    # Layer 3: verify the output. Every skill must be written in the resume,
    # outside the sentences that looked like instructions.
    removed: list[str] = []
    if prepared.guarded:
        evidence = evidence_text(
            prepared.llm_text, scan_for_injection(prepared.llm_text)
        )
        kept, removed = ground_skills(data.skills, evidence)
        data = data.model_copy(update={"skills": kept})

    return ParseOutcome(
        data=data,
        skills_removed=removed,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
        latency_ms=result.latency_ms,
    )


def flags_for(prepared: PreparedResume, outcome: ParseOutcome) -> dict[str, Any]:
    return {
        "injection_patterns": prepared.injection_patterns,
        "skills_removed": outcome.skills_removed,
        "pii_redacted": prepared.pii_redacted,
    }
