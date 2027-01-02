# backend/app/workflows/worker.py

"""
The evaluation worker (ADR 0049): python -m app.workflows.worker

Runs EvaluateVendorWorkflow and its activities from the Temporal task
queue. Scale it on its own (docker compose up --scale worker=N): the API
only starts workflows. SIGTERM stops taking new steps and lets running
ones finish (up to GRACEFUL_SHUTDOWN); an unfinished one is retried on
another worker.
"""

import asyncio
import signal
from datetime import timedelta

from temporalio.worker import Worker

from app.log import configure_logging, get_logger
from app.settings import settings
from app.workflows.activities import ACTIVITIES
from app.workflows.client import client
from app.workflows.workflow import EvaluateVendorWorkflow

log = get_logger(__name__)

GRACEFUL_SHUTDOWN = timedelta(seconds=60)
# Steps one worker runs at once: five agents of one evaluation, or parts
# of several. The rate limiter, not this, keeps model requests in bounds.
MAX_ACTIVITIES = 10


async def main() -> None:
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
    worker = Worker(
        await client(),
        task_queue=settings.temporal_task_queue,
        workflows=[EvaluateVendorWorkflow],
        activities=list(ACTIVITIES.values()),
        max_concurrent_activities=MAX_ACTIVITIES,
        graceful_shutdown_timeout=GRACEFUL_SHUTDOWN,
    )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    log.info("worker.started", task_queue=settings.temporal_task_queue)
    async with worker:
        await stop.wait()
        log.info("worker.stopping")
    log.info("worker.stopped")


if __name__ == "__main__":
    asyncio.run(main())
