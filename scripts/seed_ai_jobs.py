"""Add a few realistic open jobs, so semantic search has real text to work with.
(The 100k seeded jobs only have 5 different titles and placeholder text.)

    uv run python -m scripts.seed_ai_jobs

Then try GET /jobs/search?q=... with queries that share few words with the
titles, like "python apis", "kubernetes cloud", "machine learning models".
"""

from sqlalchemy import select

from app.ai.embeddings import get_embedder, job_text
from app.db.session import SessionLocal
from app.db.tenant import BYPASS_KEY
from app.models import Company, Job
from app.models.enums import EmploymentType, JobStatus

JOBS = [
    ("FastAPI Engineer", "Remote", "Design and ship async REST services in FastAPI. Own the PostgreSQL schema, write pytest suites and review pull requests."),
    ("Django Developer", "Austin, TX", "Maintain a Django monolith serving millions of requests a day. Optimize ORM queries and Celery background tasks."),
    ("Java Backend Engineer", "New York, NY", "Build Spring Boot microservices for payments. Kafka, PostgreSQL, and strict correctness requirements."),
    ("Go Platform Engineer", "Seattle, WA", "Write high-throughput Go services and internal tooling for service discovery and gRPC traffic."),
    ("Site Reliability Engineer", "Remote", "Run Kubernetes clusters on AWS. Terraform, Prometheus alerts, incident response and capacity planning."),
    ("Cloud Infrastructure Engineer", "Fairfax, VA", "Automate AWS infrastructure with Terraform and GitHub Actions. Harden IAM, VPCs and secrets management."),
    ("Data Engineer", "Remote", "Build batch and streaming pipelines with Airflow, Spark and dbt. Model data in Snowflake for analysts."),
    ("Analytics Engineer", "New York, NY", "Turn raw event data into clean SQL models and dashboards. dbt, BigQuery and Looker."),
    ("Machine Learning Engineer", "Seattle, WA", "Train and deploy ranking models with PyTorch. Feature pipelines, offline evaluation and A/B tests."),
    ("Applied AI Engineer", "Remote", "Build LLM features with retrieval, structured outputs and evals. Python, vector databases and prompt design."),
    ("Computer Vision Engineer", "Austin, TX", "Develop image classification and object detection models for warehouse robotics."),
    ("React Frontend Developer", "Remote", "Build accessible user interfaces with React, TypeScript and Next.js. Work closely with designers."),
    ("iOS Engineer", "New York, NY", "Ship features in Swift and SwiftUI for a consumer app with a million daily users."),
    ("Security Engineer", "Fairfax, VA", "Threat modeling, OWASP reviews, dependency scanning and secure code review for web APIs."),
    ("QA Automation Engineer", "Remote", "Write end-to-end tests with Playwright and pytest, and keep CI fast and reliable."),
    ("Database Administrator", "Seattle, WA", "Tune PostgreSQL performance, manage replication, backups and zero-downtime migrations."),
    ("Embedded Software Engineer", "Austin, TX", "Write C and C++ firmware for sensors and microcontrollers. RTOS experience preferred."),
    ("Technical Support Engineer", "Remote", "Help customers debug API integrations, write runbooks and escalate bugs to engineering."),
]  # fmt: skip


def main() -> None:
    db = SessionLocal()
    db.info[BYPASS_KEY] = True
    company = db.scalar(select(Company).where(Company.slug == "hiretrack-demo"))
    if company is None:
        company = Company(name="HireTrack Demo", slug="hiretrack-demo")
        db.add(company)
        db.flush()

    existing = set(db.scalars(select(Job.title).where(Job.company_id == company.id)))
    new = [job for job in JOBS if job[0] not in existing]
    vectors = get_embedder().embed_documents([job_text(*job) for job in new])
    for (title, location, description), vector in zip(new, vectors, strict=True):
        db.add(
            Job(
                company_id=company.id,
                title=title,
                location=location,
                description=description,
                employment_type=EmploymentType.FULL_TIME,
                status=JobStatus.OPEN,
                embedding=vector,
            )
        )
    db.commit()
    print(f"added {len(new)} jobs to company {company.id} ({company.slug})")
    db.close()


if __name__ == "__main__":
    main()
