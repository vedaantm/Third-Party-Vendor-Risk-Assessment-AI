# backend/app/workflows/client.py

"""
The API's side of the evaluation workflow (ADR 0049): start one, and
read its progress. One Temporal client per process, connected on first use.
"""

import asyncio
from typing import Any

from temporalio.client import Client, WorkflowHandle
from temporalio.common import WorkflowIDReusePolicy
from temporalio.service import RPCError

from app.log import get_logger
from app.settings import settings
from app.workflows.workflow import NAME, EvaluateVendorWorkflow

log = get_logger(__name__)

CONNECT_SECONDS = 5.0
QUERY_SECONDS = 2.0

_client: Client | None = None
_lock = asyncio.Lock()


class Unavailable(RuntimeError):
    """The Temporal server can't be reached: no evaluation can start."""


async def client() -> Client:
    global _client
    async with _lock:
        if _client is None:
            try:
                _client = await asyncio.wait_for(
                    Client.connect(
                        settings.temporal_address, namespace=settings.temporal_namespace
                    ),
                    CONNECT_SECONDS,
                )
            except (TimeoutError, RPCError, RuntimeError, OSError) as e:
                log.warning(
                    "workflow.unavailable", error=f"{type(e).__name__}: {e}"[:300]
                )
                raise Unavailable(str(e)) from e
        return _client


async def start(inp: dict) -> str:
    """
    Start EvaluateVendorWorkflow for inp; its id is the job id, so a
    second start for the same job is refused rather than run twice.
    """
    c = await client()
    try:
        handle: WorkflowHandle[Any, Any] = await c.start_workflow(
            NAME,
            inp,
            id=inp["job_id"],
            task_queue=settings.temporal_task_queue,
            id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
        )
    except RPCError as e:
        log.warning("workflow.start_failed", error=f"{type(e).__name__}: {e}"[:300])
        raise Unavailable(str(e)) from e
    log.info("workflow.started", workflow_id=handle.id)
    return handle.id


async def progress(workflow_id: str) -> dict | None:
    """The running workflow's {"current_step", "progress"}; None if it can't be asked."""
    try:
        c = await client()
        handle = c.get_workflow_handle(workflow_id)
        return await asyncio.wait_for(
            handle.query(EvaluateVendorWorkflow.progress), QUERY_SECONDS
        )
    except (Unavailable, TimeoutError, RPCError) as e:
        log.info(
            "workflow.progress_unavailable", error=f"{type(e).__name__}: {e}"[:200]
        )
        return None
