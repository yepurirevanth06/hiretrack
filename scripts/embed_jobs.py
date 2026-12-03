"""Backfill embeddings for open jobs that don't have one yet.

    uv run python -m scripts.embed_jobs                 # embed, index updated row by row
    uv run python -m scripts.embed_jobs --rebuild-index # drop index, embed, build it once

For a big first load, building the HNSW index once at the end is much faster
than inserting every vector into an existing index.
"""

import argparse
import time

from sqlalchemy import select, text

from app.ai.embeddings import get_embedder, job_text
from app.db.session import SessionLocal
from app.db.tenant import BYPASS_KEY
from app.models import Job
from app.models.enums import JobStatus
from app.repositories.job_repository import JobRepository

INDEX_SQL = """
CREATE INDEX ix_jobs_embedding_hnsw_open ON jobs
USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64)
WHERE status = 'open'
"""


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch-size", type=int, default=256)
    parser.add_argument("--rebuild-index", action="store_true")
    args = parser.parse_args()

    embedder = get_embedder()
    db = SessionLocal()
    db.info[BYPASS_KEY] = True  # an admin script, run as the table owner

    if args.rebuild_index:
        db.execute(text("DROP INDEX IF EXISTS ix_jobs_embedding_hnsw_open"))
        db.commit()

    started, done, last_id = time.perf_counter(), 0, 0
    while True:
        # Keyset pagination again (Day 6): fast no matter how far along we are.
        batch = db.execute(
            select(Job.id, Job.title, Job.location, Job.description)
            .where(
                Job.status == JobStatus.OPEN, Job.embedding.is_(None), Job.id > last_id
            )
            .order_by(Job.id)
            .limit(args.batch_size)
        ).all()
        if not batch:
            break

        vectors = embedder.embed_documents(
            [job_text(r.title, r.location, r.description) for r in batch]
        )
        JobRepository(db).set_embeddings(
            [{"id": r.id, "embedding": v} for r, v in zip(batch, vectors, strict=True)]
        )
        db.commit()  # one transaction per batch: progress survives a crash

        done += len(batch)
        last_id = batch[-1].id
        rate = done / (time.perf_counter() - started)
        print(f"\rembedded {done:,} jobs ({rate:,.0f}/s)", end="", flush=True)

    print(f"\nembedding took {time.perf_counter() - started:.1f}s")

    if args.rebuild_index:
        index_started = time.perf_counter()
        db.execute(text("SET maintenance_work_mem = '512MB'"))
        db.execute(text(INDEX_SQL))
        db.commit()
        print(f"index build took {time.perf_counter() - index_started:.1f}s")

    db.execute(text("ANALYZE jobs"))
    db.commit()
    db.close()


if __name__ == "__main__":
    main()
