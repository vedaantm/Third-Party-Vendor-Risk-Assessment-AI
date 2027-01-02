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

Every call is async; the blocking client calls run in a thread.
"""

import asyncio
import os
import tempfile
from functools import lru_cache
from pathlib import Path
from typing import Any, Protocol

from app.log import get_logger
from app.settings import settings

log = get_logger(__name__)

CONTENT_TYPE = "application/pdf"


class Missing(LookupError):
    """No stored file under that key."""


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

    async def ready(self) -> None:
        """Raises unless the bucket can be reached with these credentials."""
        await asyncio.to_thread(self._client.head_bucket, Bucket=self.bucket)


@lru_cache(maxsize=1)
def _s3() -> S3Storage:
    return S3Storage()


def store() -> Storage:
    """The configured storage (read per call: tests change the settings)."""
    if settings.document_storage == "s3":
        return _s3()
    return LocalStorage(settings.document_storage_dir)
