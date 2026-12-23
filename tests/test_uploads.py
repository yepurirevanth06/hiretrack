import base64
import hashlib
import json
from collections.abc import Callable
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from botocore.exceptions import EndpointConnectionError
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app import worker
from app.main import app
from app.models import Resume, Task
from app.services.resume_upload_service import MAX_RESUME_BYTES, ResumeUploadService
from app.storage import ObjectStorage, get_storage
from tests.conftest import engine
from tests.test_resume_parsing import RESUME_TEXT, make_pdf

Run = Callable[[], list[Task]]


def start(
    client: TestClient, user: dict, content_type: str = "text/plain", name: str = "CV"
):
    return client.post(
        "/me/resumes/uploads",
        json={"name": name, "content_type": content_type},
        headers=user["headers"],
    )


def browser_upload(storage: ObjectStorage, started: dict, data: bytes) -> None:
    """What the browser does with the presigned form: put the file in storage.
    (The fake S3 can't receive real form posts; the presigned POST itself is
    checked against a real S3 server in the end-to-end run.)"""
    storage.client.put_object(
        Bucket=storage.bucket,
        Key=started["upload"]["fields"]["key"],
        Body=data,
        ContentType=started["upload"]["fields"]["Content-Type"],
    )


def complete(client: TestClient, user: dict, resume_id: int):
    return client.post(f"/me/resumes/{resume_id}/complete", headers=user["headers"])


@pytest.fixture
def uploaded(client: TestClient, storage: ObjectStorage) -> Callable[..., dict]:
    def _uploaded(
        user: dict, data: bytes = RESUME_TEXT.encode(), **kwargs: Any
    ) -> dict:
        started = start(client, user, **kwargs).json()
        browser_upload(storage, started, data)
        response = complete(client, user, started["resume"]["id"])
        assert response.status_code == 200, response.text
        return response.json()

    return _uploaded


def exists(storage: ObjectStorage, key: str) -> bool:
    return storage.size(key) is not None


# --- Step 1: the upload form ----------------------------------------------


def test_starting_an_upload_returns_a_presigned_form_with_strict_conditions(
    client: TestClient, candidate: dict
) -> None:
    response = start(client, candidate, "application/pdf")

    assert response.status_code == 201
    body = response.json()
    resume, upload = body["resume"], body["upload"]
    assert resume["upload_status"] == "pending"
    assert resume["file_hash"] is None
    # We pick the key: random, under the candidate's own prefix.
    key = upload["fields"]["key"]
    assert key.startswith(f"resumes/{candidate['candidate_id']}/")
    assert key.endswith(".pdf")
    assert upload["expires_in_seconds"] == 600

    policy = json.loads(base64.b64decode(upload["fields"]["policy"]))
    conditions = policy["conditions"]
    assert ["content-length-range", 1, MAX_RESUME_BYTES] in conditions
    assert {"Content-Type": "application/pdf"} in conditions
    assert {"key": key} in conditions


def test_only_pdf_and_text_uploads_are_offered(
    client: TestClient, candidate: dict
) -> None:
    assert start(client, candidate, "text/html").status_code == 422


def test_a_pending_upload_is_not_in_the_library_yet(
    client: TestClient, candidate: dict, open_job: dict
) -> None:
    pending = start(client, candidate).json()["resume"]

    assert client.get("/me/resumes", headers=candidate["headers"]).json() == []
    applying = client.post(
        f"/jobs/{open_job['id']}/applications",
        json={"resume_id": pending["id"]},
        headers=candidate["headers"],
    )
    assert applying.status_code == 404


# --- Step 3: verifying what arrived ---------------------------------------


def test_completing_verifies_the_file_and_queues_parsing(
    client: TestClient, db: Session, candidate: dict, uploaded: Callable, run_tasks: Run
) -> None:
    body = uploaded(candidate)

    resume = body["resume"]
    assert resume["upload_status"] == "uploaded"
    # The hash is ours, computed from the stored bytes, not reported by anyone.
    assert resume["file_hash"] == hashlib.sha256(RESUME_TEXT.encode()).hexdigest()
    assert resume["size_bytes"] == len(RESUME_TEXT.encode())
    assert body["parse_task"]["status"] == "queued"

    [task] = run_tasks()
    assert task.status == "succeeded"
    assert task.payload == {"resume_id": resume["id"]}  # no resume text in the queue
    profile = client.get(
        f"/me/resumes/{resume['id']}/profile", headers=candidate["headers"]
    )
    assert "FastAPI" in profile.json()["data"]["skills"]


def test_a_pdf_upload_is_parsed_from_storage(
    candidate: dict, uploaded: Callable, run_tasks: Run, client: TestClient
) -> None:
    pdf = make_pdf(
        ["Jane Doe", "3 years with Java and Spring Boot", "Also Kafka and Redis"]
    )
    resume = uploaded(candidate, pdf, content_type="application/pdf")["resume"]

    [task] = run_tasks()

    assert task.status == "succeeded", task.last_error
    profile = client.get(
        f"/me/resumes/{resume['id']}/profile", headers=candidate["headers"]
    )
    assert "Kafka" in profile.json()["data"]["skills"]


def test_completing_before_uploading_is_a_conflict(
    client: TestClient, candidate: dict
) -> None:
    pending = start(client, candidate).json()["resume"]
    assert complete(client, candidate, pending["id"]).status_code == 409


def test_completing_twice_returns_the_same_task(
    client: TestClient, db: Session, candidate: dict, uploaded: Callable
) -> None:
    first = uploaded(candidate)
    again = complete(client, candidate, first["resume"]["id"])

    assert again.status_code == 200
    assert again.json()["parse_task"]["id"] == first["parse_task"]["id"]
    assert db.scalar(select(func.count()).select_from(Task)) == 1


@pytest.mark.parametrize(
    ("content_type", "data", "message"),
    [
        ("application/pdf", b"<html><script>alert(1)</script></html>" * 5, "isn't one"),
        ("text/plain", b"Jane Doe resume \x00\x01\x02 binary" * 5, "binary data"),
        ("text/plain", "Jane Doe café resume".encode("latin-1") * 5, "UTF-8"),
        ("text/plain", b"too short", "No readable text"),
    ],
)
def test_files_that_are_not_what_they_claim_are_rejected_and_deleted(
    client: TestClient,
    storage: ObjectStorage,
    candidate: dict,
    content_type: str,
    data: bytes,
    message: str,
) -> None:
    started = start(client, candidate, content_type).json()
    browser_upload(storage, started, data)

    response = complete(client, candidate, started["resume"]["id"])

    assert response.status_code == 422
    assert message in response.json()["error"]["message"]
    assert not exists(storage, started["upload"]["fields"]["key"])


def test_an_oversized_file_is_rejected_even_if_storage_let_it_through(
    client: TestClient, storage: ObjectStorage, candidate: dict
) -> None:
    started = start(client, candidate).json()
    browser_upload(storage, started, b"a" * (MAX_RESUME_BYTES + 10))

    assert complete(client, candidate, started["resume"]["id"]).status_code == 413
    assert not exists(storage, started["upload"]["fields"]["key"])


def test_the_same_file_twice_points_to_the_existing_resume(
    client: TestClient,
    db: Session,
    storage: ObjectStorage,
    candidate: dict,
    uploaded: Callable,
) -> None:
    first = uploaded(candidate)["resume"]
    started = start(client, candidate).json()
    browser_upload(storage, started, RESUME_TEXT.encode())

    response = complete(client, candidate, started["resume"]["id"])

    assert response.status_code == 409
    assert f"resume {first['id']}" in response.json()["error"]["message"]
    assert db.get(Resume, started["resume"]["id"]) is None  # the duplicate is discarded
    assert not exists(storage, started["upload"]["fields"]["key"])


def test_someone_elses_upload_cannot_be_completed(
    client: TestClient,
    storage: ObjectStorage,
    candidate: dict,
    make_candidate: Callable,
) -> None:
    started = start(client, candidate).json()
    browser_upload(storage, started, RESUME_TEXT.encode())
    stranger = make_candidate("stranger")

    assert complete(client, stranger, started["resume"]["id"]).status_code == 404


def test_old_style_resumes_cannot_be_completed(
    client: TestClient, candidate: dict, resume: dict
) -> None:
    assert complete(client, candidate, resume["id"]).status_code == 409


# --- Downloads -------------------------------------------------------------


def location(response: Any) -> tuple[str, dict[str, list[str]]]:
    url = urlparse(response.headers["location"])
    return url.path, parse_qs(url.query)


def test_downloads_redirect_to_a_short_lived_attachment_link(
    client: TestClient, storage: ObjectStorage, candidate: dict, uploaded: Callable
) -> None:
    resume = uploaded(candidate, name='My "best" CV\r\n')["resume"]

    response = client.get(
        f"/me/resumes/{resume['id']}/file",
        headers=candidate["headers"],
        follow_redirects=False,
    )

    assert response.status_code == 307
    path, query = location(response)
    assert storage.bucket in response.headers["location"]
    assert path.endswith(resume["file_key"])
    assert query["X-Amz-Expires"] == ["300"]
    # Always a download, never rendered inline; the name can't break the header.
    assert query["response-content-disposition"] == [
        'attachment; filename="My best CV.txt"'
    ]


def test_nobody_else_can_download_a_candidates_resume(
    client: TestClient, candidate: dict, uploaded: Callable, make_candidate: Callable
) -> None:
    resume = uploaded(candidate)["resume"]
    stranger = make_candidate("stranger")

    response = client.get(
        f"/me/resumes/{resume['id']}/file", headers=stranger["headers"]
    )
    assert response.status_code == 404


def test_a_client_chosen_key_never_becomes_a_download_link(
    client: TestClient, candidate: dict, uploaded: Callable, make_candidate: Callable
) -> None:
    """The deprecated endpoint stores whatever key the client sends. If those
    resumes could be downloaded, pointing one at another candidate's key would
    hand out their file."""
    victim_key = uploaded(candidate)["resume"]["file_key"]
    attacker = make_candidate("attacker")
    spoofed = client.post(
        "/me/resumes",
        json={"name": "mine", "file_key": victim_key, "file_hash": "f" * 64},
        headers=attacker["headers"],
    ).json()

    response = client.get(
        f"/me/resumes/{spoofed['id']}/file", headers=attacker["headers"]
    )
    assert response.status_code == 404


def test_the_jobs_recruiters_can_download_the_applied_resume(
    client: TestClient,
    candidate: dict,
    uploaded: Callable,
    open_job: dict,
    recruiter: dict,
    make_recruiter: Callable,
) -> None:
    resume = uploaded(candidate)["resume"]
    application = client.post(
        f"/jobs/{open_job['id']}/applications",
        json={"resume_id": resume["id"]},
        headers=candidate["headers"],
    ).json()
    url = f"/applications/{application['id']}/resume/file"
    other_company = make_recruiter("globex")

    allowed = client.get(url, headers=recruiter["headers"], follow_redirects=False)
    refused = client.get(url, headers=other_company["headers"], follow_redirects=False)

    assert allowed.status_code == 307
    assert location(allowed)[0].endswith(resume["file_key"])
    assert refused.status_code == 404


# --- The worker and housekeeping ------------------------------------------


class BrokenStorage(ObjectStorage):
    def read(self, key: str, max_bytes: int) -> bytes:
        raise EndpointConnectionError(endpoint_url="http://storage:8333")


def test_a_storage_outage_during_parsing_is_retried(
    db: Session,
    storage: ObjectStorage,
    candidate: dict,
    uploaded: Callable,
    run_tasks: Run,
) -> None:
    uploaded(candidate)
    app.dependency_overrides[get_storage] = lambda: BrokenStorage(
        storage.client, storage.bucket
    )

    [task] = run_tasks()

    assert (task.status, task.attempts) == ("queued", 1)
    assert "EndpointConnectionError" in task.last_error


def test_abandoned_uploads_are_cleaned_up(
    client: TestClient,
    db: Session,
    storage: ObjectStorage,
    candidate: dict,
    uploaded: Callable,
) -> None:
    kept = uploaded(candidate)["resume"]
    recent = start(client, candidate).json()
    old = start(client, candidate, name="Old").json()
    browser_upload(storage, old, b"half-finished")
    db.execute(
        update(Resume)
        .where(Resume.id == old["resume"]["id"])
        .values(created_at=func.now() - timedelta(days=2))
    )
    db.commit()

    assert ResumeUploadService(db, storage).cleanup_abandoned() == 1

    assert db.get(Resume, old["resume"]["id"]) is None
    assert not exists(storage, old["upload"]["fields"]["key"])
    assert db.get(Resume, recent["resume"]["id"]) is not None  # still has time
    assert db.get(Resume, kept["id"]) is not None


def test_the_cleanup_command_runs(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    storage: ObjectStorage,
) -> None:
    from sqlalchemy.orm import sessionmaker

    monkeypatch.setattr(worker, "SessionLocal", sessionmaker(engine))
    monkeypatch.setattr(worker, "get_storage", lambda: storage)
    monkeypatch.setattr("sys.argv", ["app.worker", "cleanup-uploads"])

    worker.main()

    assert "removed 0 abandoned upload(s)" in capsys.readouterr().out


def test_the_bucket_is_created_if_missing(storage: ObjectStorage) -> None:
    fresh = ObjectStorage(storage.client, f"{storage.bucket}-new")
    fresh.ensure_bucket()
    fresh.ensure_bucket()  # and leaves an existing one alone
    assert storage.client.head_bucket(Bucket=fresh.bucket)


def test_the_old_endpoints_are_marked_deprecated(client: TestClient) -> None:
    paths = client.get("/openapi.json").json()["paths"]
    assert paths["/me/resumes"]["post"]["deprecated"] is True
    assert paths["/me/resumes/{resume_id}/parse"]["post"]["deprecated"] is True
    assert "deprecated" not in paths["/me/resumes/uploads"]["post"]
