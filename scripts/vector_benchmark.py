"""How fast is the HNSW index, and how much accuracy does it trade for speed?

    uv run python -m scripts.vector_benchmark

For each sample query it runs the search twice: once with the index
(approximate) and once with the index disabled (exact, scans every open job).
Recall@10 = how many of the true 10 nearest jobs the index also found.
"""

import statistics
import time

from sqlalchemy import text

from app.db.session import SessionLocal
from app.db.tenant import BYPASS_KEY

SAMPLES = 50
K = 10
SEARCH = """
SELECT embedding <=> CAST(:q AS vector) AS distance
FROM jobs
WHERE status = 'open' AND embedding IS NOT NULL
ORDER BY embedding <=> CAST(:q AS vector)
LIMIT :k
"""


def run(db, query: str, *, exact: bool, ef_search: int) -> tuple[list[float], float]:
    db.execute(text(f"SET LOCAL hnsw.ef_search = {ef_search}"))
    if exact:
        db.execute(text("SET LOCAL enable_indexscan = off"))
    started = time.perf_counter()
    distances = list(db.execute(text(SEARCH), {"q": query, "k": K}).scalars())
    elapsed_ms = (time.perf_counter() - started) * 1000
    db.rollback()  # ends the transaction, so the SET LOCALs reset
    return distances, elapsed_ms


def main() -> None:
    db = SessionLocal()
    db.info[BYPASS_KEY] = True
    total = db.execute(
        text(
            "SELECT count(*) FROM jobs WHERE status = 'open' AND embedding IS NOT NULL"
        )
    ).scalar_one()
    queries = list(
        db.execute(
            text(
                "SELECT embedding::text FROM jobs WHERE status = 'open' "
                "AND embedding IS NOT NULL ORDER BY random() LIMIT :n"
            ),
            {"n": SAMPLES},
        ).scalars()
    )
    db.rollback()
    print(f"{total:,} embedded open jobs, {len(queries)} sample queries, top {K}\n")

    exact_results = [run(db, q, exact=True, ef_search=40) for q in queries]
    exact_ms = [ms for _, ms in exact_results]
    print(f"exact scan      p50 {statistics.median(exact_ms):7.2f} ms   recall 1.000")

    for ef_search in (10, 40, 100):
        recalls, times = [], []
        for query, (truth, _) in zip(queries, exact_results, strict=True):
            found, ms = run(db, query, exact=False, ef_search=ef_search)
            # Compare distances, not ids: seeded jobs share identical text, so
            # several different ids can be equally correct answers.
            cutoff = truth[-1] + 1e-6
            recalls.append(sum(d <= cutoff for d in found) / len(truth))
            times.append(ms)
        print(
            f"hnsw ef={ef_search:<4}   p50 {statistics.median(times):7.2f} ms   "
            f"recall {statistics.mean(recalls):.3f}"
        )
    db.close()


if __name__ == "__main__":
    main()
