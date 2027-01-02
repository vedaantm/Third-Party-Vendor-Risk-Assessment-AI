# backend/app/services/blobs.py

"""
Large results in object storage, not in JSON columns (ADR 0051).

A finished job's full result and an evaluation's per-agent outputs are
tens to hundreds of kilobytes each. Kept in Postgres they bloat the rows
every list query and backup carries, and the database is the part that
is hardest to scale. So they are written, gzipped, to the same storage as
uploaded documents (app/services/storage.py: S3-compatible, or a local
folder), and the row keeps only the key.

Keys are made here from the org and the row's own id, never from a
client. A key is only ever read after the row that names it was read, and
rows are filtered by org (row-level security), so one org can't reach
another's blob.

Rows written before this keep their JSON column, and readers take the
column when there is no key (scripts/blobs_to_storage.py moves them).
"""

import gzip
import json
from typing import Any

from app.services import storage

CONTENT_TYPE = "application/json"
# Fast, and most of the saving: results are repetitive JSON
LEVEL = 6


def job_result_key(org_id: str, job_id: str) -> str:
    return f"blobs/{org_id}/jobs/{job_id}/result.json.gz"


def agent_outputs_key(org_id: str, evaluation_id: str) -> str:
    return f"blobs/{org_id}/evaluations/{evaluation_id}/agent_outputs.json.gz"


def encode(value: Any) -> bytes:
    return gzip.compress(
        json.dumps(value, separators=(",", ":")).encode(), compresslevel=LEVEL
    )


def decode(data: bytes) -> Any:
    return json.loads(gzip.decompress(data))


async def save(key: str, value: Any) -> str:
    """Store value under key (replacing it: a retried step writes the same) and return key."""
    await storage.store().put_bytes(encode(value), key, CONTENT_TYPE)
    return key


async def load(key: str) -> Any:
    """Raises storage.Missing when nothing is stored under key."""
    return decode(await storage.store().read(key))


async def column_or_blob(column: Any, key: str | None) -> Any:
    """A row's value: from storage when it has a key, else its old JSON column."""
    if key:
        return await load(key)
    return column
