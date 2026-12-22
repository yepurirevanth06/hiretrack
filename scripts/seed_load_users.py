"""Accounts and data for load testing: one recruiter with an open job, and
candidates who each have a parsed resume and have applied to that job.

    uv run python -m scripts.seed_load_users            # 20 candidates
    uv run python -m scripts.seed_load_users --count 50

Safe to run again: existing accounts are reused. Profiles are written
directly (no Claude calls), so seeding costs nothing.
"""

import argparse

from sqlalchemy import select

from app.ai.embeddings import get_embedder, job_text
from app.ai.matching import profile_text
from app.ai.resume_parser import PROMPT_VERSION
from app.db.session import SessionLocal
from app.db.tenant import BYPASS_KEY
from app.models import Application, Job, Resume, ResumeProfile, User
from app.models.enums import EmploymentType, JobStatus
from app.schemas.auth import CandidateRegister, CompanyRegister
from app.services.auth_service import AuthService

PASSWORD = "loadtest-password"
RECRUITER_EMAIL = "load-recruiter@example.com"

PROFILES = [
    (
        "Backend engineer building Python APIs",
        ["Python", "FastAPI", "PostgreSQL", "Docker"],
    ),
    (
        "Java engineer for payment systems",
        ["Java", "Spring Boot", "Kafka", "PostgreSQL"],
    ),
    ("Frontend developer for web interfaces", ["React", "TypeScript", "CSS"]),
    ("Data engineer building pipelines", ["Python", "Spark", "Airflow", "SQL"]),
]


def candidate_email(i: int) -> str:
    return f"load-candidate-{i}@example.com"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=20)
    args = parser.parse_args()

    db = SessionLocal()
    db.info[BYPASS_KEY] = True  # an admin script, run as the table owner
    auth = AuthService(db)
    embedder = get_embedder()

    recruiter = db.scalar(select(User).where(User.email == RECRUITER_EMAIL))
    if recruiter is None:
        recruiter = auth.register_company(
            CompanyRegister(
                company_name="Load Test Co",
                company_slug="load-test-co",
                email=RECRUITER_EMAIL,
                password=PASSWORD,
            )
        )
    job = db.scalar(select(Job).where(Job.company_id == recruiter.company_id))
    if job is None:
        title, location = "Python Backend Engineer (load test)", "Remote"
        description = "Build REST APIs with Python, FastAPI and PostgreSQL."
        job = Job(
            company_id=recruiter.company_id,
            title=title,
            location=location,
            description=description,
            employment_type=EmploymentType.FULL_TIME,
            status=JobStatus.OPEN,
            embedding=embedder.embed_documents(
                [job_text(title, location, description)]
            )[0],
        )
        db.add(job)
        db.commit()

    created = 0
    for i in range(args.count):
        email = candidate_email(i)
        user = db.scalar(select(User).where(User.email == email))
        if user is not None:
            continue
        user = auth.register_candidate(
            CandidateRegister(
                email=email, password=PASSWORD, full_name=f"Load Candidate {i}"
            )
        )
        summary, skills = PROFILES[i % len(PROFILES)]
        data = {
            "summary": summary,
            "skills": skills,
            "total_years_experience": 3.0,
            "experience": [],
            "education": [],
        }
        resume = Resume(
            candidate_id=user.candidate_id,
            name="Load test resume",
            file_key=f"loadtest/{i}.pdf",
            file_hash=f"{i:064d}",
        )
        db.add(resume)
        db.flush()
        db.add(
            ResumeProfile(
                resume_id=resume.id,
                text_hash=f"loadtest-{i}",
                model="loadtest",
                prompt_version=PROMPT_VERSION,
                data=data,
                input_tokens=0,
                output_tokens=0,
                latency_ms=0,
                flags={},
                embedding=embedder.embed_documents([profile_text(data)])[0],
            )
        )
        db.add(
            Application(
                job_id=job.id, candidate_id=user.candidate_id, resume_id=resume.id
            )
        )
        db.commit()
        created += 1

    print(f"recruiter {RECRUITER_EMAIL}, job {job.id}, {created} new candidates")
    print(f"password for every load test account: {PASSWORD}")
    db.close()


if __name__ == "__main__":
    main()
