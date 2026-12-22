"""Standard retrieval and extraction metrics, written out so each one is easy
to explain in an interview."""

import math
from collections.abc import Sequence


def precision_recall_f1(
    predicted: set[str], expected: set[str]
) -> tuple[float, float, float]:
    """Precision: how much of what we found is right. Recall: how much of
    what's right we found. F1: their harmonic mean (low if either is low)."""
    if not predicted and not expected:
        return 1.0, 1.0, 1.0
    hits = len(predicted & expected)
    precision = hits / len(predicted) if predicted else 0.0
    recall = hits / len(expected) if expected else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return precision, recall, f1


def precision_at_k(ranked: Sequence[str], relevant: dict[str, int], k: int) -> float:
    """Share of the top k results that are relevant at all (grade >= 1)."""
    return sum(1 for item in ranked[:k] if relevant.get(item, 0) >= 1) / k


def reciprocal_rank(
    ranked: Sequence[str], relevant: dict[str, int], grade: int = 2
) -> float:
    """1 / position of the first strong match (1.0 if it's first, 0.5 if
    second...). Averaged over queries this is MRR."""
    for position, item in enumerate(ranked, start=1):
        if relevant.get(item, 0) >= grade:
            return 1 / position
    return 0.0


def ndcg_at_k(ranked: Sequence[str], relevant: dict[str, int], k: int) -> float:
    """Normalized discounted cumulative gain: rewards putting the most
    relevant items highest, with graded relevance (2 = strong, 1 = partial).
    1.0 means the best possible order."""

    def dcg(grades: Sequence[int]) -> float:
        return sum((2**g - 1) / math.log2(i + 2) for i, g in enumerate(grades[:k]))

    ideal = dcg(sorted(relevant.values(), reverse=True))
    return dcg([relevant.get(item, 0) for item in ranked]) / ideal if ideal else 0.0
