"""Upload a resume the way a browser would, against a running API, storage
and worker, and watch it get parsed.

    uv run python -m scripts.parse_demo                       # the sample resume
    uv run python -m scripts.parse_demo path/to/resume.pdf --uploads 5

For each upload: ask the API for a presigned form, POST the file straight to
object storage, ask the API to verify it (which queues parsing), poll the task,
then fetch the download link. Also shows storage refusing a file over the
limit. Start everything first:

    docker compose up -d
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


def upload(api: httpx.Client, name: str, content: bytes, content_type: str) -> dict:
    """The three steps of a direct-to-storage upload. Returns the completion."""
    started = time.monotonic()
    form = api.post(
        "/me/resumes/uploads", json={"name": name, "content_type": content_type}
    )
    form.raise_for_status()
    resume, presigned = form.json()["resume"], form.json()["upload"]
    asked = time.monotonic()
    # Straight to storage, not to our API: a plain multipart form post.
    stored = httpx.post(
        presigned["url"],
        data=presigned["fields"],
        files={"file": (name, content, content_type)},
    )
    sent = time.monotonic()
    if stored.status_code >= 300:
        return {"error": f"storage said {stored.status_code}: {_s3_error(stored.text)}"}
    done = api.post(f"/me/resumes/{resume['id']}/complete")
    verified = time.monotonic()
    if done.status_code != 200:
        return {"error": f"complete said {done.status_code}: {done.text}"}
    return {
        **done.json(),
        "timing": f"form {1000 * (asked - started):.0f} ms, "
        f"to storage {1000 * (sent - asked):.0f} ms, "
        f"verify {1000 * (verified - sent):.0f} ms",
    }


def _s3_error(xml: str) -> str:
    start, end = xml.find("<Code>"), xml.find("</Code>")
    return xml[start + 6 : end] if start >= 0 else xml[:80]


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
        for n in range(1, args.uploads + 1):
            # A unique line each time, so neither the duplicate check nor the
            # parse cache can answer it.
            body = content
            if content_type == "text/plain":
                body = content + f"\n#{time.time()}".encode()
            result = upload(api, args.file.name, body, content_type)
            if "error" in result:
                print(f"upload {n}: {result['error']}")
                continue
            resume, task = result["resume"], result["parse_task"]
            print(f"upload {n}: resume {resume['id']} stored ({result['timing']})")
            started, last = time.monotonic(), None
            while task["status"] not in ("succeeded", "dead"):
                if (task["status"], task["attempts"]) != last:
                    last = (task["status"], task["attempts"])
                    print(
                        f"  task {task['id']}: {task['status']}, attempt {task['attempts']}"
                    )
                time.sleep(0.2)
                task = api.get(f"/tasks/{task['id']}").json()
            print(
                f"  parsed: {task['status']} after {time.monotonic() - started:.1f} s"
                + (f": {task['last_error']}" if task["status"] == "dead" else "")
            )
            link = api.get(f"/me/resumes/{resume['id']}/file", follow_redirects=False)
            file = httpx.get(link.headers["location"])
            print(
                f"  download link works: {file.status_code}, {len(file.content)} bytes, "
                f"same file: {hashlib.sha256(file.content).hexdigest() == resume['file_hash']}"
            )

        too_big = upload(api, "huge.txt", b"x" * (3 * 1024 * 1024), "text/plain")
        print(f"a 3 MB file: {too_big.get('error', 'accepted?!')}")


if __name__ == "__main__":
    main()
