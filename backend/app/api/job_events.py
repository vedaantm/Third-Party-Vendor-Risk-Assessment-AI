# backend/app/api/job_events.py

"""
GET /jobs/{job_id}/events: a job's progress as server-sent events (ADR 0051).

The page opens one stream and is told each change, instead of asking
every few seconds. Each event is `event: job`, with the same JSON as
GET /jobs/{job_id}; the stream ends after the job completes or fails.

Any API process can serve any stream: the handler reads the job's row
(and, for a running workflow, asks Temporal) once a second and sends it
when it has changed. Nothing is kept in the process, so there are no
sticky sessions, and a stream cut by a restart is picked up by another
process when the client reconnects. Each read uses a short database
session of its own: a stream never holds a connection while it waits.

A stream ends, and the client reconnects, when:
- STREAM_SECONDS have passed, so a revoked token or role stops being
  served within that time (the reconnect is authorised again);
- this process is shutting down (/readyz already says so);
- the job can no longer be read.
A comment line every HEARTBEAT_SECONDS keeps proxies from closing an idle
stream, and `X-Accel-Buffering: no` stops nginx holding events back.
"""

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import OrgId
from app.authz import require
from app.db.database import get_db
from app.db.tenant import tenant_scope
from app.log import get_logger
from app.services import job_status

from . import probes

router = APIRouter()
log = get_logger(__name__)

TICK_SECONDS = 1.0
HEARTBEAT_SECONDS = 15.0
STREAM_SECONDS = 600.0
RETRY_MS = 3000  # how long the client waits before reconnecting

Sessions = Callable[[], contextlib.AbstractAsyncContextManager[AsyncSession]]


def _sessions(request: Request) -> Sessions:
    """
    Short sessions from the app's own get_db (or a test's override of it):
    one per read, so a waiting stream holds no connection.
    """
    provider = request.app.dependency_overrides.get(get_db, get_db)
    return contextlib.asynccontextmanager(provider)


def event(data: dict[str, Any]) -> bytes:
    return f"event: job\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode()


async def _read(sessions: Sessions, org_id: str, job_id: str) -> dict[str, Any] | None:
    with tenant_scope(org_id):
        async with sessions() as db:
            return await job_status.snapshot(db, job_id)


async def _stream(
    request: Request,
    sessions: Sessions,
    org_id: str,
    job_id: str,
    first: dict[str, Any],
) -> AsyncIterator[bytes]:
    started = last_sent = time.monotonic()
    yield f"retry: {RETRY_MS}\n\n".encode()
    yield event(first)
    sent = first
    while sent.get("status") not in job_status.FINISHED:
        await asyncio.sleep(TICK_SECONDS)
        now = time.monotonic()
        if (
            probes.draining()
            or now - started >= STREAM_SECONDS
            or await request.is_disconnected()
        ):
            return
        try:
            current = await _read(sessions, org_id, job_id)
        except Exception as e:  # noqa: BLE001 (the client reconnects and reads again)
            log.warning(
                "job_events.read_failed", error=f"{type(e).__name__}: {e}"[:200]
            )
            return
        if current is None:
            return
        if current != sent:
            yield event(current)
            sent, last_sent = current, now
        elif now - last_sent >= HEARTBEAT_SECONDS:
            yield b": keep-alive\n\n"
            last_sent = now


@router.get("/jobs/{job_id}/events", dependencies=[require("can_view")])
async def job_events(job_id: str, request: Request, org_id: OrgId) -> StreamingResponse:
    """
    Server-sent events for one job. Another org's job is 404, exactly like
    one that doesn't exist, before any stream starts.
    """
    sessions = _sessions(request)
    first = await _read(sessions, org_id, job_id)
    if first is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return StreamingResponse(
        _stream(request, sessions, org_id, job_id, first),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
