# backend/app/api/probes.py

"""
Liveness and readiness (ADR 0050), for a load balancer or orchestrator
running several API processes.

  GET /healthz   the process answers: 200 while it runs, draining or not.
                 A failure means restart it.
  GET /readyz    send it traffic: 200 when the database answers and, with
                 WORKFLOW_ENGINE=temporal, Temporal does (no evaluation can
                 start without it), and, with DOCUMENT_STORAGE=s3, the
                 bucket does. 503 otherwise, and 503 from the moment the
                 process is told to stop, so the balancer takes it out of
                 rotation while uvicorn finishes the requests in flight.

Redis is reported but never makes the process unready: every use of it
degrades without it (caches miss, limits allow), and taking every API
process out of rotation because a cache is down would turn a slower
service into no service. ClamAV (MALWARE_SCAN=clamav) is reported the
same way: without it uploads are refused (503) but every evaluation runs.

No sign-in and no org data: each check says only ok or down.
"""

import asyncio
import signal
from collections.abc import Callable
from types import FrameType
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.db.database import AsyncSessionLocal
from app.db.repositories import ping
from app.log import get_logger
from app.settings import settings

log = get_logger(__name__)

router = APIRouter()
CHECK_SECONDS = 2.0

_draining = False


def draining() -> bool:
    return _draining


def start_draining() -> None:
    global _draining
    if not _draining:
        _draining = True
        log.info("api.draining")


def on_sigterm() -> Callable[[], None]:
    """
    Mark the process draining on SIGTERM, then hand the signal to the
    handler already installed (uvicorn's, which stops accepting new
    connections and lets the open requests finish). Returns the undo.
    """
    try:
        previous = signal.getsignal(signal.SIGTERM)
    except ValueError:  # not the main thread (a test client)
        return lambda: None

    def handle(signum: int, frame: FrameType | None) -> None:
        start_draining()
        if callable(previous):
            previous(signum, frame)

    try:
        signal.signal(signal.SIGTERM, handle)
    except ValueError:
        return lambda: None

    def undo() -> None:
        signal.signal(signal.SIGTERM, previous)

    return undo


async def _check(probe: Callable[[], Any]) -> bool:
    try:
        return bool(await asyncio.wait_for(probe(), CHECK_SECONDS))
    except Exception as e:  # noqa: BLE001 (any failure means down, not a 500)
        log.info("readyz.check_failed", error=f"{type(e).__name__}: {e}"[:200])
        return False


async def _database() -> bool:
    async with AsyncSessionLocal() as db:
        await ping(db)
    return True


async def _redis() -> bool:
    from app.services.cache import _get_redis

    client = await _get_redis()
    return client is not None and bool(await client.ping())


async def _temporal() -> bool:
    from app.workflows import client as workflow_client

    return await workflow_client.healthy()


async def _bucket() -> bool:
    from app.services import storage

    await storage._s3().ready()
    return True


async def _clamav() -> bool:
    from app.services import malware

    await malware.ping()
    return True


@router.get("/healthz", include_in_schema=False)
async def healthz() -> dict:
    return {"status": "ok"}


@router.get("/readyz", include_in_schema=False)
async def readyz() -> JSONResponse:
    required: dict[str, Callable[[], Any]] = {"database": _database}
    if settings.workflow_engine == "temporal":
        required["temporal"] = _temporal
    if settings.document_storage == "s3":
        required["storage"] = _bucket
    reported: dict[str, Callable[[], Any]] = {"redis": _redis}
    if settings.malware_scan == "clamav":
        reported["clamav"] = _clamav
    names = [*required, *reported]
    results = await asyncio.gather(
        *(_check(p) for p in [*required.values(), *reported.values()])
    )
    checks = {n: "ok" if up else "down" for n, up in zip(names, results, strict=True)}
    ready = not _draining and all(checks[n] == "ok" for n in required)
    body: dict[str, Any] = {"status": "ready" if ready else "unready", "checks": checks}
    if _draining:
        body["draining"] = True
    return JSONResponse(status_code=200 if ready else 503, content=body)
