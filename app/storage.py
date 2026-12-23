"""Object storage for resume files, through the S3 API.

Locally that's SeaweedFS in Docker (MinIO's community edition was archived in
2026); in production the same code talks to AWS S3 or any S3-compatible
store, only the settings change.

Files never pass through the API. The API hands the browser a presigned POST:
a short-lived, signed form that lets it upload one object straight to
storage, under conditions the storage server enforces itself:

- exactly the key we chose (it can't overwrite someone else's file),
- exactly the content type it declared,
- between 1 byte and the size limit.

Downloads work the same way in reverse: a presigned GET that expires in
minutes and forces `Content-Disposition: attachment`, so a file is never
rendered inline in the browser (an uploaded "PDF" that's really HTML can't run
scripts on our domain). The bucket itself stays private.
"""

import logging
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import boto3
from botocore.client import BaseClient
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.core.config import settings

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class PresignedUpload:
    url: str
    fields: dict[str, str]


class ObjectStorage:
    def __init__(
        self, client: BaseClient, bucket: str, presign_client: BaseClient | None = None
    ):
        self.client = client
        self.bucket = bucket
        # Presigned URLs are opened by the browser, which may reach storage at a
        # different address than the API does (inside Docker, "storage:8333"
        # for the API vs "localhost:8333" for the browser). A signature covers
        # the host, so those URLs must be signed for the public address.
        self.presign_client = presign_client or client

    def presign_upload(
        self, key: str, content_type: str, max_bytes: int, expires_seconds: int
    ) -> PresignedUpload:
        post: dict[str, Any] = self.presign_client.generate_presigned_post(
            self.bucket,
            key,
            Fields={"Content-Type": content_type},
            Conditions=[
                {"Content-Type": content_type},
                ["content-length-range", 1, max_bytes],
            ],
            ExpiresIn=expires_seconds,
        )
        return PresignedUpload(url=post["url"], fields=post["fields"])

    def presign_download(self, key: str, filename: str, expires_seconds: int) -> str:
        safe_name = (
            "".join(c for c in filename if c.isalnum() or c in "._- ")[:100] or "resume"
        )
        return self.presign_client.generate_presigned_url(
            "get_object",
            Params={
                "Bucket": self.bucket,
                "Key": key,
                "ResponseContentDisposition": f'attachment; filename="{safe_name}"',
            },
            ExpiresIn=expires_seconds,
        )

    def size(self, key: str) -> int | None:
        """The object's size in bytes, or None if nothing was uploaded."""
        try:
            return self.client.head_object(Bucket=self.bucket, Key=key)["ContentLength"]
        except ClientError as exc:
            if exc.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
                return None
            raise

    def read(self, key: str, max_bytes: int) -> bytes:
        """Read at most max_bytes (+1, so callers can tell it was too big)."""
        response = self.client.get_object(
            Bucket=self.bucket, Key=key, Range=f"bytes=0-{max_bytes}"
        )
        return response["Body"].read()

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=key)

    def ensure_bucket(self) -> None:
        try:
            self.client.head_bucket(Bucket=self.bucket)
        except ClientError:
            self.client.create_bucket(Bucket=self.bucket)
            log.info("created bucket %s", self.bucket)


def _client(endpoint_url: str | None) -> BaseClient:
    return boto3.client(
        "s3",
        endpoint_url=endpoint_url,
        aws_access_key_id=settings.s3_access_key,
        aws_secret_access_key=settings.s3_secret_key,
        region_name=settings.s3_region,
        config=Config(
            signature_version="s3v4",
            # bucket in the path (host/bucket/key), which local stores need
            s3={"addressing_style": "path"},
            connect_timeout=2,
            read_timeout=10,
            retries={"max_attempts": 2, "mode": "standard"},
        ),
    )


@lru_cache
def _storage() -> ObjectStorage:
    public = settings.s3_public_endpoint_url
    return ObjectStorage(
        _client(settings.s3_endpoint_url),
        settings.s3_bucket,
        presign_client=_client(public) if public else None,
    )


@lru_cache  # once per process, however many times the app starts
def ensure_bucket_once() -> None:
    """Create the bucket if it's missing, so a fresh `docker compose up` just
    works. Never stops the API from starting: uploads fail clearly instead."""
    try:
        _storage().ensure_bucket()
    except (BotoCoreError, ClientError) as exc:
        log.warning("object storage unavailable at startup: %s", exc)


def get_storage() -> ObjectStorage:
    """FastAPI dependency. Tests replace it with an in-memory fake S3 (moto)."""
    return _storage()
