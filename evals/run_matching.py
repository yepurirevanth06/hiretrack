"""Measure candidate-job matching against hand-labeled relevance, and compare
weightings of meaning vs skills.

    uv run python -m evals.run_matching                  # real embeddings (fastembed)
    uv run python -m evals.run_matching --embedder fake  # offline, instant

Each labeled candidate ranks all 18 jobs from scripts/seed_ai_jobs.py. We
report nDCG@5, precision@3 and MRR for several semantic weights; the API uses
0.7 today, and this is how you check whether that's a good choice.
"""

import argparse
import json
import statistics
from pathlib import Path
from typing import Any

from app.ai.embeddings import Embedder, FakeEmbedder, get_embedder, job_text
from app.ai.matching import (
    SEMANTIC_WEIGHT,
    cosine_similarity,
    profile_text,
    score_match,
)
from app.ai.skills import canonicalize, extract_skills
from evals.metrics import ndcg_at_k, precision_at_k, reciprocal_rank
from scripts.seed_ai_jobs import JOBS

DATA = Path(__file__).parent / "data" / "matching.json"
WEIGHTS = (
    1.0,
    0.85,
    SEMANTIC_WEIGHT,
    0.5,
    0.0,
)  # 1.0 = meaning only, 0.0 = skills only


def evaluate_matching(
    embedder: Embedder, weights: tuple[float, ...] = WEIGHTS
) -> dict[float, dict[str, float]]:
    candidates = json.loads(DATA.read_text())["candidates"]
    titles = [title for title, _, _ in JOBS]
    job_vectors = embedder.embed_documents([job_text(*job) for job in JOBS])
    job_skills = [
        extract_skills(f"{title}\n{description}") for title, _, description in JOBS
    ]
    profile_vectors = embedder.embed_documents(
        [profile_text(c["profile"]) for c in candidates]
    )

    results: dict[float, dict[str, float]] = {}
    for weight in weights:
        ndcg, p3, rr = [], [], []
        for candidate, vector in zip(candidates, profile_vectors, strict=True):
            skills = canonicalize(candidate["profile"]["skills"])
            scores = [
                score_match(
                    cosine_similarity(vector, job_vector),
                    skills,
                    jskills,
                    semantic_weight=weight,
                ).score
                for job_vector, jskills in zip(job_vectors, job_skills, strict=True)
            ]
            ranked = [
                t for _, t in sorted(zip(scores, titles, strict=True), reverse=True)
            ]
            ndcg.append(ndcg_at_k(ranked, candidate["relevant"], 5))
            p3.append(precision_at_k(ranked, candidate["relevant"], 3))
            rr.append(reciprocal_rank(ranked, candidate["relevant"]))
        results[weight] = {
            "ndcg@5": statistics.mean(ndcg),
            "precision@3": statistics.mean(p3),
            "mrr": statistics.mean(rr),
        }
    return results


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--embedder", choices=["fastembed", "fake"], default="fastembed"
    )
    args = parser.parse_args()

    embedder: Any = FakeEmbedder() if args.embedder == "fake" else get_embedder()
    results = evaluate_matching(embedder)

    print(f"{'semantic weight':<18}{'nDCG@5':>8}{'P@3':>8}{'MRR':>8}")
    best = max(results, key=lambda w: results[w]["ndcg@5"])
    for weight, m in results.items():
        label = f"{weight:.2f}" + (" (API)" if weight == SEMANTIC_WEIGHT else "")
        mark = "  <- best nDCG" if weight == best else ""
        print(
            f"{label:<18}{m['ndcg@5']:>8.3f}{m['precision@3']:>8.3f}{m['mrr']:>8.3f}{mark}"
        )


if __name__ == "__main__":
    main()
