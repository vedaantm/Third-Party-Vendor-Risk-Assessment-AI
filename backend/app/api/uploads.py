# backend/app/api/uploads.py
"""
Receive one PDF from a multipart upload, enforcing the limits as bytes arrive.

An `UploadFile` parameter makes Starlette parse the whole body before the
endpoint runs, spooling file parts to a temp file with no size limit. So
neither the invite token nor MAX_UPLOAD_BYTES could stop a large upload: both
were checked after every byte had been received. The portal upload endpoint
takes the raw Request instead, checks the token, and only then calls
receive_pdf(), which:

- refuses a declared Content-Length over the limit before reading anything;
- counts the body as it streams (chunked uploads have no Content-Length) and
  stops with 413 as soon as the file, or the body as a whole, passes the limit;
- checks the part's content type and the %PDF- magic bytes as soon as they
  arrive, so a non-PDF is refused without reading the rest;
- writes the file to a temp file under the storage directory as it goes,
  hashing it on the way, so it is never held in memory in full.

The caller moves the temp file into place (same filesystem, so os.replace)
or deletes it; on any error here it is deleted before the error is raised.
"""

import asyncio
import hashlib
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from fastapi import HTTPException, Request
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import MultipartParser, parse_options_header

PDF_CONTENT_TYPES = {"application/pdf", "application/x-pdf"}
PDF_MAGIC = b"%PDF-"
FILE_FIELD = b"file"
# Room for the boundaries and part headers around the file itself
MULTIPART_OVERHEAD = 16 * 1024
# All header bytes of one part (Content-Disposition, Content-Type, ...)
MAX_PART_HEADER_BYTES = 8 * 1024

NOT_A_PDF = "Only PDF files are accepted"


@dataclass
class ReceivedFile:
    path: Path  # temp file: the caller moves it into place or deletes it
    filename: str | None
    size: int
    sha256: str


def _too_large(limit: int) -> HTTPException:
    return HTTPException(status_code=413, detail=f"File is larger than {limit} bytes")


def _boundary(request: Request) -> bytes:
    mime, params = parse_options_header(request.headers.get("content-type"))
    boundary = params.get(b"boundary")
    if mime != b"multipart/form-data" or not boundary:
        raise HTTPException(
            status_code=422, detail="Expected a multipart/form-data body with a file"
        )
    return boundary


def _declared_length(request: Request) -> int | None:
    raw = request.headers.get("content-length")
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid Content-Length") from None


class _Receiver:
    """
    MultipartParser callbacks for one request. They run inside
    parser.write(); file bytes are queued in `pending` and written by the
    caller off the event loop.
    """

    def __init__(self, limit: int, temp_path: Path) -> None:
        self.limit = limit
        self.temp_path = temp_path
        self.handle: BinaryIO | None = None
        self.hasher = hashlib.sha256()
        self.size = 0
        self.head = b""  # the first bytes, for the magic check
        self.filename: str | None = None
        self.seen_file = False
        self.in_file = False
        self.ended = False
        self.pending: list[bytes] = []
        self._header_field = b""
        self._header_value = b""
        self._headers: dict[bytes, bytes] = {}
        self._header_bytes = 0

    # ── part headers ──

    def on_part_begin(self) -> None:
        self._headers, self._header_bytes = {}, 0
        self._header_field = self._header_value = b""

    def _count_header(self, n: int) -> None:
        self._header_bytes += n
        if self._header_bytes > MAX_PART_HEADER_BYTES:
            raise HTTPException(status_code=413, detail="Part headers are too large")

    def on_header_field(self, data: bytes, start: int, end: int) -> None:
        self._count_header(end - start)
        self._header_field += data[start:end]

    def on_header_value(self, data: bytes, start: int, end: int) -> None:
        self._count_header(end - start)
        self._header_value += data[start:end]

    def on_header_end(self) -> None:
        self._headers[self._header_field.strip().lower()] = self._header_value.strip()
        self._header_field = self._header_value = b""

    def on_headers_finished(self) -> None:
        disposition, params = parse_options_header(
            self._headers.get(b"content-disposition")
        )
        if disposition != b"form-data" or params.get(b"name") != FILE_FIELD:
            return  # another field: its bytes count toward the body limit only
        if self.seen_file:
            raise HTTPException(status_code=422, detail="Upload one file at a time")
        content_type, _ = parse_options_header(self._headers.get(b"content-type"))
        if content_type.decode("latin-1").lower() not in PDF_CONTENT_TYPES:
            raise HTTPException(status_code=415, detail=NOT_A_PDF)
        raw_name = params.get(b"filename")
        self.filename = raw_name.decode("utf-8", "replace") if raw_name else None
        self.seen_file = self.in_file = True

    # ── part data ──

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        if not self.in_file:
            return
        chunk = data[start:end]
        self.size += len(chunk)
        if self.size > self.limit:
            raise _too_large(self.limit)
        if len(self.head) < len(PDF_MAGIC):
            self.head += chunk[: len(PDF_MAGIC) - len(self.head)]
            if not PDF_MAGIC.startswith(self.head):
                raise HTTPException(status_code=415, detail=NOT_A_PDF)
        self.hasher.update(chunk)
        self.pending.append(chunk)

    def on_part_end(self) -> None:
        self.in_file = False

    def on_end(self) -> None:
        self.ended = True

    def callbacks(self) -> dict:
        return {
            "on_part_begin": self.on_part_begin,
            "on_header_field": self.on_header_field,
            "on_header_value": self.on_header_value,
            "on_header_end": self.on_header_end,
            "on_headers_finished": self.on_headers_finished,
            "on_part_data": self.on_part_data,
            "on_part_end": self.on_part_end,
            "on_end": self.on_end,
        }

    # ── temp file (called off the event loop) ──

    def flush(self) -> None:
        if not self.pending:
            return
        if self.handle is None:
            self.temp_path.parent.mkdir(parents=True, exist_ok=True)
            self.handle = self.temp_path.open("xb")
        self.handle.write(b"".join(self.pending))
        self.pending.clear()

    def close(self) -> None:
        if self.handle is not None:
            self.handle.close()
            self.handle = None


async def receive_pdf(request: Request, *, limit: int, temp_dir: Path) -> ReceivedFile:
    """
    The one PDF in the `file` field, streamed to a temp file in `temp_dir`.
    Raises HTTPException: 400 malformed, 413 too large, 415 not a PDF,
    422 no file or more than one.
    """
    body_limit = limit + MULTIPART_OVERHEAD
    declared = _declared_length(request)
    if declared is not None and declared > body_limit:
        raise _too_large(limit)
    boundary = _boundary(request)

    receiver = _Receiver(limit, temp_dir / f"{uuid.uuid4().hex}.part")
    parser = MultipartParser(boundary, receiver.callbacks())  # type: ignore[arg-type]
    received = 0
    try:
        async for chunk in request.stream():
            received += len(chunk)
            if received > body_limit:
                raise _too_large(limit)
            parser.write(chunk)
            await asyncio.to_thread(receiver.flush)
        parser.finalize()
        if not receiver.ended:
            raise HTTPException(status_code=400, detail="Malformed multipart body")
        if not receiver.seen_file:
            raise HTTPException(status_code=422, detail="No file in the `file` field")
        if not receiver.head.startswith(PDF_MAGIC):  # empty, or shorter than the magic
            raise HTTPException(status_code=415, detail=NOT_A_PDF)
    except MultipartParseError:
        receiver.close()
        receiver.temp_path.unlink(missing_ok=True)
        raise HTTPException(
            status_code=400, detail="Malformed multipart body"
        ) from None
    except BaseException:
        receiver.close()
        receiver.temp_path.unlink(missing_ok=True)
        raise
    receiver.close()
    return ReceivedFile(
        path=receiver.temp_path,
        filename=receiver.filename,
        size=receiver.size,
        sha256=receiver.hasher.hexdigest(),
    )
