"""Walk through the notification emails against a running stack, and read
what arrived in Mailpit's inbox.

    uv run python -m scripts.notify_demo

Creates a demo company with an open job and a demo candidate (new ones on
every run), uploads a resume, applies, moves the application through two
stages, unsubscribes the candidate with the link from their email, moves it
once more, and prints every email that arrived. Open http://localhost:8025 to
see them rendered. Start everything first:

    docker compose up -d
    uv run fastapi run app/main.py
    uv run python -m app.worker
"""

import argparse
import time
from pathlib import Path

import httpx

from scripts.parse_demo import upload

PASSWORD = "notify-demo-password"
SAMPLE = Path(__file__).parent / "samples" / "clean_resume.txt"


def signed_in(api_url: str, token: str) -> httpx.Client:
    return httpx.Client(
        base_url=api_url, timeout=30, headers={"Authorization": f"Bearer {token}"}
    )


def token_for(api: httpx.Client, email: str) -> str:
    response = api.post("/auth/token", data={"username": email, "password": PASSWORD})
    response.raise_for_status()
    return response.json()["access_token"]


def mailpit_messages(mailpit: str, to: str) -> list[dict]:
    response = httpx.get(f"{mailpit}/api/v1/search", params={"query": f"to:{to}"})
    response.raise_for_status()
    return response.json()["messages"]


def wait_for_emails(
    mailpit: str, to: str, count: int, timeout: float = 30
) -> list[dict]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        messages = mailpit_messages(mailpit, to)
        if len(messages) >= count:
            return messages
        time.sleep(0.5)
    return mailpit_messages(mailpit, to)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--api", default="http://localhost:8000")
    parser.add_argument("--mailpit", default="http://localhost:8025")
    args = parser.parse_args()

    run = int(time.time())
    recruiter_email = f"recruiter-{run}@demo-co.example"
    candidate_email = f"candidate-{run}@example.com"
    with httpx.Client(base_url=args.api, timeout=30) as api:
        company = api.post(
            "/auth/register/company",
            json={
                "company_name": "Demo Co",
                "company_slug": f"demo-co-{run}",
                "email": recruiter_email,
                "password": PASSWORD,
            },
        )
        company.raise_for_status()
        api.post(
            "/auth/register/candidate",
            json={
                "email": candidate_email,
                "password": PASSWORD,
                "full_name": "Jordan Lee",
            },
        ).raise_for_status()
        recruiter_token = token_for(api, recruiter_email)
        candidate_token = token_for(api, candidate_email)

    with (
        signed_in(args.api, recruiter_token) as recruiter,
        signed_in(args.api, candidate_token) as candidate,
    ):
        job = recruiter.post(
            f"/companies/{company.json()['company_id']}/jobs",
            json={
                "title": "Backend Engineer",
                "description": "Python, FastAPI and PostgreSQL",
                "location": "Remote",
                "employment_type": "full_time",
                "status": "open",
            },
        )
        job.raise_for_status()
        stored = upload(candidate, "resume.txt", SAMPLE.read_bytes(), "text/plain")
        if "error" in stored:
            raise SystemExit(stored["error"])
        application = candidate.post(
            f"/jobs/{job.json()['id']}/applications",
            json={"resume_id": stored["resume"]["id"]},
        )
        application.raise_for_status()
        app_id = application.json()["id"]
        print(f"applied: application {app_id}")

        for status in ("screening", "interview"):
            recruiter.patch(f"/applications/{app_id}/status", json={"status": status})
            print(f"recruiter moved it to {status}")

        messages = wait_for_emails(args.mailpit, candidate_email, 2)
        if not messages:
            raise SystemExit("no emails arrived: is the worker running?")
        # The same link the email's List-Unsubscribe header carries.
        detail = httpx.get(
            f"{args.mailpit}/api/v1/message/{messages[0]['ID']}/headers"
        ).json()
        link = detail["List-Unsubscribe"][0].strip("<>")
        print(f"candidate clicks unsubscribe: {httpx.post(link).status_code}")
        recruiter.patch(f"/applications/{app_id}/status", json={"status": "offer"})
        print("recruiter moved it to offer (the candidate shouldn't get this one)")

        time.sleep(3)
        print("\nemails that arrived:")
        for to in (recruiter_email, candidate_email):
            for message in reversed(mailpit_messages(args.mailpit, to)):
                print(f"  to {to}: {message['Subject']}")
        inbox = candidate.get("/me/notifications").json()
        print(f"\ncandidate's in-app inbox: {[n['title'] for n in inbox]}")
        print(f"see them rendered at {args.mailpit}")


if __name__ == "__main__":
    main()
