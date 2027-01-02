# backend/app/workflows/worker.py

"""
The evaluation worker (ADR 0049): python -m app.workflows.worker [--lane L]

Runs EvaluateVendorWorkflow and its activities from one lane's Temporal
task queue (ADR 0050: interactive, the default, bulk or monitoring). Run
workers for every lane in use, and scale each on its own (docker compose
up --scale worker-bulk=N): the API only starts workflows. SIGTERM stops taking new steps and lets running
ones finish (up to GRACEFUL_SHUTDOWN); an unfinished one is retried on
another worker.
"""

import argparse
import asyncio
import signal
from datetime import timedelta

from temporalio.worker import Worker

from app.db import database
from app.log import configure_logging, get_logger
from app.services.documents import pipeline as document_pipeline
from app.settings import settings
from app.workflows import lanes
from app.workflows.activities import ACTIVITIES, DOCUMENT_ACTIVITIES
from app.workflows.client import client
from app.workflows.document_workflow import ParseDocumentWorkflow
from app.workflows.workflow import EvaluateVendorWorkflow

log = get_logger(__name__)

GRACEFUL_SHUTDOWN = timedelta(seconds=60)


async def main(lane: str = lanes.DEFAULT) -> None:
    task_queue = lanes.queue(lane)
    configure_logging(settings.log_level, settings.log_format)
    if settings.llm_gateway_url and settings.llm_gateway_key is None:
        # Every model call would fail mid-evaluation; say so once, at start
        log.error(
            "worker.no_gateway_key",
            hint="run make gateway-key, then restart the worker",
        )
        raise SystemExit(
            "LLM_GATEWAY_URL is set but LLM_GATEWAY_KEY is not: run make gateway-key"
        )
    # One database connection for each step it may run at once (ADR 0051)
    await database.use_pool_size(settings.worker_max_activities)
    workflows: list[type] = [EvaluateVendorWorkflow]
    activities = list(ACTIVITIES.values())
    if lane == lanes.DEFAULT:
        # Document parses run in the interactive lane: a vendor is waiting
        workflows.append(ParseDocumentWorkflow)
        activities += DOCUMENT_ACTIVITIES
    worker = Worker(
        await client(),
        task_queue=task_queue,
        workflows=workflows,
        activities=activities,
        max_concurrent_activities=settings.worker_max_activities,
        graceful_shutdown_timeout=GRACEFUL_SHUTDOWN,
    )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    log.info("worker.started", task_queue=task_queue, lane=lane)
    if lane == lanes.DEFAULT and settings.enable_vendor_portal:
        # Documents left pending while Temporal was unreachable
        try:
            await document_pipeline.requeue_pending()
        except Exception:
            log.exception("documents.requeue_failed")
    async with worker:
        await stop.wait()
        log.info("worker.stopping")
    log.info("worker.stopped")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--lane", choices=lanes.LANES, default=lanes.DEFAULT)
    asyncio.run(main(parser.parse_args().lane))
