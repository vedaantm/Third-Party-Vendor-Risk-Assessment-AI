# backend/app/services/storage.py

"""
Where uploaded vendor documents are kept (ADR 0050), and large results
(app/services/blobs.py, ADR 0051).

The API only receives a file and hands it over; a worker, possibly on
another machine, reads it back to parse it. So the file can't live in the
API process's own folder once there is more than one process: with
DOCUMENT_STORAGE=s3 it goes to an S3-compatible bucket (docker-compose
runs SeaweedFS; any S3 service works), which every API process and worker
reads. DOCUMENT_STORAGE=local keeps the folder (DOCUMENT_STORAGE_DIR), for
one process and for tests.

Keys are server-made ("<org>/<engagement>/<document>.pdf"): a client's
filename never becomes part of one. The upload itself is first streamed to
a local temporary file (app/api/uploads.py), where its size and type are
checked, and only then stored.

With S3, a vendor's browser may also send the file straight to the bucket
(ADR 0052): presign_upload() signs a POST form for one server-made key
under incoming/, limited in size and type by the signature itself, and
the API then reads it back (fetch_to), checks and scans it like any
upload, and stores it under its document key. What is left under
incoming/ (an upload never completed) is removed by sweep_incoming().

Every call is async; the blocking client calls run in a thread.
"""

import asyncio
import os
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Protocol

from app.log import get_logger
from app.settings import settings

log = get_logger(__name__)

CONTENT_TYPE = "application/pdf"


INCOMING_PREFIX = "incoming/"


class Missing(LookupError):
    """No stored file under that key."""


class DirectUploadUnavailable(RuntimeError):
    """This storage can't take a file straight from a browser (local)."""


@dataclass(frozen=True)
class PresignedUpload:
    url: str
    fields: dict[str, str]
    expires_at: datetime


class Storage(Protocol):
    def incoming_dir(self) -> Path:
        """A local folder an upload is streamed into before put()."""
        ...

    async def put(self, source: Path, key: str) -> None:
        """Store the local file source under key; source is then gone."""
        ...

    async def put_bytes(self, data: bytes, key: str, content_type: str) -> None:
        """Store data under key, replacing what was there."""
        ...

    async def read(self, key: str) -> bytes: ...

    async def delete(self, key: str) -> None:
        """Remove key; nothing stored there is not an error."""
        ...

    async def presign_upload(
        self, key: str, max_bytes: int, expires_in: int
    ) -> PresignedUpload:
        """A form a browser posts the file with. DirectUploadUnavailable."""
        ...

    async def fetch_to(self, key: str, target: Path, max_bytes: int) -> int:
        """Copy key to a local file. Missing, ValueError (too large)."""
        ...

    async def sweep_incoming(self, older_than: timedelta) -> int:
        """Remove direct uploads older than that never completed."""
        ...


class LocalStorage:
    def __init__(self, root: str):
        self.root = Path(root)

    def incoming_dir(self) -> Path:
        # Under the root: put() is then a rename on the same filesystem
        return self.root / ".incoming"

    def _path(self, key: str) -> Path:
        root = self.root.resolve()
        path = (root / key).resolve()
        if not path.is_relative_to(root):
            raise ValueError("the storage key points outside the storage directory")
        return path

    async def put(self, source: Path, key: str) -> None:
        target = self._path(key)

        def move() -> None:
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(source, target)

        await asyncio.to_thread(move)

    async def put_bytes(self, data: bytes, key: str, content_type: str) -> None:
        target = self._path(key)

        def write() -> None:
            # A temporary file, then a rename: a reader never sees half of it
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".put.")
            try:
                with os.fdopen(fd, "wb") as out:
                    out.write(data)
                os.replace(tmp, target)
            finally:
                Path(tmp).unlink(missing_ok=True)

        await asyncio.to_thread(write)

    async def read(self, key: str) -> bytes:
        path = self._path(key)
        if not path.is_file():
            raise Missing(key)
        return await asyncio.to_thread(path.read_bytes)

    async def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)

    async def presign_upload(
        self, key: str, max_bytes: int, expires_in: int
    ) -> PresignedUpload:
        raise DirectUploadUnavailable("local storage takes uploads through the API")

    async def fetch_to(self, key: str, target: Path, max_bytes: int) -> int:
        raise DirectUploadUnavailable("local storage takes uploads through the API")

    async def sweep_incoming(self, older_than: timedelta) -> int:
        return 0  # nothing is ever uploaded straight to a folder


class S3Storage:
    def __init__(self) -> None:
        import boto3
        from botocore.config import Config

        secret = settings.s3_secret_access_key
        self.bucket = settings.s3_bucket
        self._client: Any = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint_url,
            region_name=settings.s3_region,
            aws_access_key_id=settings.s3_access_key_id,
            aws_secret_access_key=secret.get_secret_value() if secret else None,
            config=Config(
                connect_timeout=5,
                read_timeout=30,
                retries={"max_attempts": 3, "mode": "standard"},
            ),
        )

    def incoming_dir(self) -> Path:
        return Path(tempfile.gettempdir()) / "vendoriq-incoming"

    async def put(self, source: Path, key: str) -> None:
        def upload() -> None:
            self._client.upload_file(
                str(source), self.bucket, key, ExtraArgs={"ContentType": CONTENT_TYPE}
            )
            source.unlink(missing_ok=True)

        await asyncio.to_thread(upload)

    async def put_bytes(self, data: bytes, key: str, content_type: str) -> None:
        await asyncio.to_thread(
            self._client.put_object,
            Bucket=self.bucket,
            Key=key,
            Body=data,
            ContentType=content_type,
        )

    async def read(self, key: str) -> bytes:
        from botocore.exceptions import ClientError

        def download() -> bytes:
            try:
                body = self._client.get_object(Bucket=self.bucket, Key=key)["Body"]
            except ClientError as e:
                if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                    raise Missing(key) from e
                raise
            with body:
                data: bytes = body.read()
            return data

        return await asyncio.to_thread(download)

    async def delete(self, key: str) -> None:
        await asyncio.to_thread(self._client.delete_object, Bucket=self.bucket, Key=key)

    def _signer(self) -> Any:
        """A client for the URL the browser uses (S3_PUBLIC_ENDPOINT_URL)."""
        if not settings.s3_public_endpoint_url:
            return self._client
        return _public_s3_client()

    async def presign_upload(
        self, key: str, max_bytes: int, expires_in: int
    ) -> PresignedUpload:
        """
        A POST form for exactly this key: the bucket refuses a file over
        max_bytes, another key, or another content type, because each is
        part of the signed policy.
        """
        conditions: list[Any] = [
            {"Content-Type": CONTENT_TYPE},
            ["content-length-range", 1, max_bytes],
        ]
        form = await asyncio.to_thread(
            self._signer().generate_presigned_post,
            Bucket=self.bucket,
            Key=key,
            Fields={"Content-Type": CONTENT_TYPE},
            Conditions=conditions,
            ExpiresIn=expires_in,
        )
        return PresignedUpload(
            url=str(form["url"]),
            fields={str(k): str(v) for k, v in form["fields"].items()},
            expires_at=datetime.now(UTC) + timedelta(seconds=expires_in),
        )

    async def fetch_to(self, key: str, target: Path, max_bytes: int) -> int:
        """
        Copy key into the local file target, refusing (ValueError) an object
        over max_bytes before reading it. Raises Missing. Returns its size.
        """
        from botocore.exceptions import ClientError

        def download() -> int:
            try:
                head = self._client.head_object(Bucket=self.bucket, Key=key)
            except ClientError as e:
                if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                    raise Missing(key) from e
                raise
            size = int(head.get("ContentLength", 0))
            if size > max_bytes:
                raise ValueError(f"the object is {size} bytes, over {max_bytes}")
            target.parent.mkdir(parents=True, exist_ok=True)
            self._client.download_file(self.bucket, key, str(target))
            return target.stat().st_size

        return await asyncio.to_thread(download)

    async def sweep_incoming(self, older_than: timedelta) -> int:
        """Delete direct uploads never completed; how many went."""
        cutoff = datetime.now(UTC) - older_than

        def sweep() -> int:
            removed = 0
            paginator = self._client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=self.bucket, Prefix=INCOMING_PREFIX):
                stale = [
                    {"Key": item["Key"]}
                    for item in page.get("Contents", [])
                    if item["LastModified"] < cutoff
                ]
                for i in range(0, len(stale), 1000):
                    self._client.delete_objects(
                        Bucket=self.bucket, Delete={"Objects": stale[i : i + 1000]}
                    )
                removed += len(stale)
            return removed

        return await asyncio.to_thread(sweep)

    async def ready(self) -> None:
        """Raises unless the bucket can be reached with these credentials."""
        await asyncio.to_thread(self._client.head_bucket, Bucket=self.bucket)


@lru_cache(maxsize=1)
def _s3() -> S3Storage:
    return S3Storage()


@lru_cache(maxsize=1)
def _public_s3_client() -> Any:
    """Signs with the browser's view of the bucket; never sends a request."""
    import boto3
    from botocore.config import Config

    secret = settings.s3_secret_access_key
    return boto3.client(
        "s3",
        endpoint_url=settings.s3_public_endpoint_url,
        region_name=settings.s3_region,
        aws_access_key_id=settings.s3_access_key_id,
        aws_secret_access_key=secret.get_secret_value() if secret else None,
        config=Config(signature_version="s3v4"),
    )


def store() -> Storage:
    """The configured storage (read per call: tests change the settings)."""
    if settings.document_storage == "s3":
        return _s3()
    return LocalStorage(settings.document_storage_dir)
