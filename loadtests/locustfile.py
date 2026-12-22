"""Realistic traffic for HireTrack.

Start the API without auto-reload, then run Locust:

    uv run fastapi run app/main.py
    uv run locust -f loadtests/locustfile.py --host http://localhost:8000 \\
        --headless -u 50 -r 10 -t 60s --csv loadtests/results/baseline

Three kinds of visitors, mixed the way a job board's traffic usually is: most
people browse and search without logging in, some candidates check their
applications and matches, a few recruiters review applicants. No request here
calls Claude, so load tests cost nothing.

Run `LoginStorm` on its own to see what password hashing costs under load:

    uv run locust -f loadtests/locustfile.py --host http://localhost:8000 \\
        --headless -u 20 -r 5 -t 30s LoginStorm
"""

import random

from locust import HttpUser, between, task

PASSWORD = "loadtest-password"
CANDIDATES = 20  # matches scripts/seed_load_users.py
SEARCHES = [
    "python apis",
    "kubernetes cloud",
    "machine learning models",
    "react frontend",
    "data pipelines",
    "security reviews",
    "java microservices",
]


def login(user: HttpUser, email: str) -> dict[str, str]:
    response = user.client.post(
        "/auth/token",
        data={"username": email, "password": PASSWORD},
        name="/auth/token",
    )
    response.raise_for_status()
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


class Browser(HttpUser):
    """Not logged in: lists jobs, pages through them, opens one, searches."""

    weight = 6
    wait_time = between(1, 3)

    @task(4)
    def browse_jobs(self) -> None:
        page = self.client.get("/jobs?limit=20", name="/jobs").json()
        if page["items"]:
            job = random.choice(page["items"])
            self.client.get(f"/jobs/{job['id']}", name="/jobs/[id]")
        if page.get("next_cursor"):
            self.client.get(
                f"/jobs?limit=20&cursor={page['next_cursor']}", name="/jobs (page 2)"
            )

    @task(2)
    def search(self) -> None:
        self.client.get(
            f"/jobs/search?q={random.choice(SEARCHES)}", name="/jobs/search"
        )


class Candidate(HttpUser):
    """Logs in once, then checks applications and job matches."""

    weight = 3
    wait_time = between(1, 3)

    def on_start(self) -> None:
        self.headers = login(
            self, f"load-candidate-{random.randrange(CANDIDATES)}@example.com"
        )
        resumes = self.client.get(
            "/me/resumes", headers=self.headers, name="/me/resumes"
        )
        self.resume_id = resumes.json()[0]["id"]

    @task(3)
    def my_applications(self) -> None:
        self.client.get(
            "/me/applications", headers=self.headers, name="/me/applications"
        )

    @task(2)
    def job_matches(self) -> None:
        self.client.get(
            f"/me/job-matches?resume_id={self.resume_id}",
            headers=self.headers,
            name="/me/job-matches",
        )


class Recruiter(HttpUser):
    """Logs in once, then reviews the ranked applicants for their job."""

    weight = 1
    wait_time = between(2, 5)

    def on_start(self) -> None:
        self.headers = login(self, "load-recruiter@example.com")
        me = self.client.get("/auth/me", headers=self.headers, name="/auth/me").json()
        jobs = self.client.get(
            f"/jobs?company_id={me['company_id']}",
            headers=self.headers,
            name="/jobs (own)",
        ).json()
        self.job_id = jobs["items"][0]["id"]

    @task
    def ranked_applicants(self) -> None:
        self.client.get(
            f"/jobs/{self.job_id}/applications/ranked",
            headers=self.headers,
            name="/jobs/[id]/applications/ranked",
        )


class LoginStorm(HttpUser):
    """Only logs in, over and over. Not part of the normal mix (weight 0):
    run it on its own to measure what Argon2 costs per login."""

    weight = 0
    wait_time = between(0.1, 0.5)

    @task
    def log_in(self) -> None:
        login(self, f"load-candidate-{random.randrange(CANDIDATES)}@example.com")
