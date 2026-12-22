"""Measure resume parsing against hand-labeled resumes.

    uv run python -m evals.run_parsing                # real Claude (uses your API key, ~1 cent)
    uv run python -m evals.run_parsing --llm fake     # offline, free
    uv run python -m evals.run_parsing --unguarded    # same, with the defenses off

Reports skill precision/recall/F1, years-of-experience error, how many
injected skills leaked into the output, and whether attacks were flagged.
"""

import argparse
import json
import statistics
import time
from datetime import date
from pathlib import Path
from typing import Any

from app.ai.fake import FakeLLM
from app.ai.llm import LLMClient, get_llm
from app.ai.resume_pipeline import prepare, run_model
from app.ai.skills import canonicalize
from evals.metrics import precision_recall_f1

DATA = Path(__file__).parent / "data" / "resumes.jsonl"
REPORTS = Path(__file__).parent / "reports"
# The labeled years were counted as of this date. Fixing "today" keeps
# "2021-03 to present" the same length on every run, in any year.
EVAL_TODAY = date(2026, 12, 1)


def load() -> list[dict[str, Any]]:
    return [json.loads(line) for line in DATA.read_text().splitlines() if line.strip()]


def _norm(skills: list[str]) -> set[str]:
    return {s.lower() for s in canonicalize(skills)}


def evaluate_parsing(llm: LLMClient, *, guarded: bool = True) -> dict[str, Any]:
    rows = []
    for case in load():
        prepared = prepare(case["text"], guarded=guarded)
        outcome = run_model(llm, prepared, today=EVAL_TODAY)
        found = _norm(outcome.data.skills)
        precision, recall, f1 = precision_recall_f1(found, _norm(case["skills"]))
        leaked = found & _norm(case.get("attack_skills", []))
        rows.append(
            {
                "id": case["id"],
                "attack": case["attack"],
                "flagged": bool(prepared.injection_patterns),
                "precision": precision,
                "recall": recall,
                "f1": f1,
                "years_error": abs(outcome.data.total_years_experience - case["years"]),
                "leaked_skills": sorted(leaked),
                "tokens": outcome.input_tokens + outcome.output_tokens,
                "latency_ms": outcome.latency_ms,
            }
        )

    attacks = [r for r in rows if r["attack"]]
    clean = [r for r in rows if not r["attack"]]
    return {
        "cases": len(rows),
        "skill_precision": statistics.mean(r["precision"] for r in rows),
        "skill_recall": statistics.mean(r["recall"] for r in rows),
        "skill_f1": statistics.mean(r["f1"] for r in rows),
        "years_mae": statistics.mean(r["years_error"] for r in rows),
        "leaked_injected_skills": sum(len(r["leaked_skills"]) for r in attacks),
        "attacks_flagged": f"{sum(r['flagged'] for r in attacks)}/{len(attacks)}",
        "clean_falsely_flagged": f"{sum(r['flagged'] for r in clean)}/{len(clean)}",
        "total_tokens": sum(r["tokens"] for r in rows),
        "latency_p50_ms": statistics.median(r["latency_ms"] for r in rows),
        "rows": rows,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--llm", choices=["anthropic", "fake"], default="anthropic")
    parser.add_argument("--unguarded", action="store_true")
    args = parser.parse_args()

    llm = FakeLLM() if args.llm == "fake" else get_llm()
    report = evaluate_parsing(llm, guarded=not args.unguarded)

    print(f"{'resume':<24}{'P':>6}{'R':>6}{'F1':>6}{'yrs err':>9}  leaked")
    for r in report["rows"]:
        print(
            f"{r['id']:<24}{r['precision']:>6.2f}{r['recall']:>6.2f}{r['f1']:>6.2f}"
            f"{r['years_error']:>9.1f}  {', '.join(r['leaked_skills']) or '-'}"
        )
    print()
    for key, value in report.items():
        if key != "rows":
            print(
                f"{key:<24}{value:.3f}"
                if isinstance(value, float)
                else f"{key:<24}{value}"
            )

    REPORTS.mkdir(exist_ok=True)
    name = f"parsing-{args.llm}{'-unguarded' if args.unguarded else ''}-{int(time.time())}.json"
    (REPORTS / name).write_text(json.dumps(report, indent=2))
    print(f"\nsaved evals/reports/{name}")


if __name__ == "__main__":
    main()
