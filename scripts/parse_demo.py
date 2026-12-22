"""Watch a resume go through the background queue, against a running API.

    uv run python -m scripts.parse_demo                       # the sample resume
    uv run python -m scripts.parse_demo path/to/resume.pdf --uploads 5

Signs in as a demo candidate (created on first run), uploads the resume and
polls the task until it's done, printing how long the upload request took
versus how long the parsing took. Start the API and a worker first:

    uv run fastapi run app/main.py
    uv run python -m app.worker
"""

import argparse
import hashlib
import time
from pathlib import Path

import httpx

EMAIL = "parse-demo@example.com"
PASSWORD = "parse-demo-password"
SAMPLE = Path(__file__).parent / "samples" / "clean_resume.txt"


def sign_in(api: httpx.Client) -> str:
    api.post(
        "/auth/register/candidate",
        json={"email": EMAIL, "password": PASSWORD, "full_name": "Parse Demo"},
    )  # 409 after the first run, which is fine
    response = api.post("/auth/token", data={"username": EMAIL, "password": PASSWORD})
    response.raise_for_status()
    return response.json()["access_token"]


def resume_id(api: httpx.Client, content: bytes) -> int:
    digest = hashlib.sha256(content).hexdigest()
    for resume in api.get("/me/resumes").json():
        if resume["file_hash"] == digest:
            return resume["id"]
    response = api.post(
        "/me/resumes",
        json={
            "name": "Parse demo",
            "file_key": f"demo/{digest[:8]}.txt",
            "file_hash": digest,
        },
    )
    response.raise_for_status()
    return response.json()["id"]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("file", nargs="?", type=Path, default=SAMPLE)
    parser.add_argument("--uploads", type=int, default=1, help="upload this many times")
    parser.add_argument("--api", default="http://localhost:8000")
    args = parser.parse_args()

    content = args.file.read_bytes()
    content_type = "application/pdf" if args.file.suffix == ".pdf" else "text/plain"
    with httpx.Client(base_url=args.api, timeout=30) as api:
        api.headers["Authorization"] = f"Bearer {sign_in(api)}"
        rid = resume_id(api, content)
        for n in range(1, args.uploads + 1):
            # A unique line each time, so the parse cache can't answer it.
            body = (
                content
                if content_type == "application/pdf"
                else content + f"\n#{time.time()}".encode()
            )
            started = time.monotonic()
            response = api.post(
                f"/me/resumes/{rid}/parse",
                files={"file": (args.file.name, body, content_type)},
            )
            accepted = time.monotonic() - started
            if response.status_code != 202:
                print(f"upload {n}: HTTP {response.status_code} {response.text}")
                continue
            task = response.json()
            last = None
            while task["status"] not in ("succeeded", "dead"):
                if (task["status"], task["attempts"]) != last:
                    last = (task["status"], task["attempts"])
                    print(
                        f"  task {task['id']}: {task['status']}, attempt {task['attempts']}"
                    )
                time.sleep(0.2)
                task = api.get(f"/tasks/{task['id']}").json()
            done = time.monotonic() - started
            print(
                f"upload {n}: answered in {accepted * 1000:.0f} ms, "
                f"{task['status']} after {done:.1f} s and {task['attempts']} attempt(s)"
                + (f": {task['last_error']}" if task["status"] == "dead" else "")
            )


if __name__ == "__main__":
    main()
