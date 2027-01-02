# backend/app/workflows/workflow.py

"""
EvaluateVendorWorkflow (ADR 0049): one evaluation as a durable workflow.

Temporal records each finished activity in the workflow's history. If the
worker running it dies, another worker replays the history and carries on
from the first step that had not finished: nothing already done is done
again, and no step is lost with a restarted API.

Each activity has its own timeout and retry policy (STEPS). Steps that
can run long (certification discovery, an agent waiting for rate-limit
tokens) send heartbeats, so a dead worker is noticed in HEARTBEAT, not
at the end of the step's whole timeout.

Progress is held by the workflow and read with the progress query
(GET /jobs/{id} asks it while the job runs).
"""

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError

with workflow.unsafe.imports_passed_through():
    from app.workflows import steps

NAME = "EvaluateVendorWorkflow"
# Long enough for a step whose event loop is busy for a while (loading the
# classifier); short enough that a dead worker's step moves on quickly
HEARTBEAT = timedelta(minutes=2)


@dataclass(frozen=True)
class StepOptions:
    timeout: timedelta
    attempts: int = 3  # 0: no limit but `total`
    heartbeat: bool = False
    longest_pause: timedelta = timedelta(seconds=30)
    total: timedelta | None = None  # every attempt and pause together


def _minutes(n: float) -> timedelta:
    return timedelta(minutes=n)


STEPS: dict[str, StepOptions] = {
    # Fails fast with SlotBusy while the org's places in its lane are
    # taken (ADR 0050); asked again every minute at most, for up to the
    # longest an evaluation can hold a place, without holding a worker
    "acquire_slot": StepOptions(
        timedelta(seconds=30),
        attempts=0,
        longest_pause=_minutes(1),
        total=timedelta(hours=6),
    ),
    "resolve_entity": StepOptions(_minutes(1), attempts=5),
    "fetch_financials": StepOptions(_minutes(3), heartbeat=True),
    "ofac_screen": StepOptions(_minutes(3), heartbeat=True),
    # Registries, trust pages and the judge's model calls
    "discover_certs": StepOptions(_minutes(15), heartbeat=True),
    "prepare_context": StepOptions(_minutes(5), heartbeat=True),
    # An agent waits for rate-limit tokens and for Groq's per-minute
    # limits (agents/retry.py) inside the step: generous, with heartbeats
    "run_agent": StepOptions(_minutes(20), attempts=2, heartbeat=True),
    "meta_decide": StepOptions(_minutes(5), heartbeat=True),
    "persist": StepOptions(_minutes(1), attempts=10),
    "mark_failed": StepOptions(_minutes(1), attempts=10),
}
# Errors a retry cannot fix: raised by the activity as themselves
NON_RETRYABLE = ["ModelQuotaExhausted", "ValueError", "KeyError", "TypeError"]


def describe(error: Exception) -> str:
    """The failed activity's readable reason, as describe_failure gave it in the worker."""
    cause: BaseException | None = (
        error.cause if isinstance(error, ActivityError) else error
    )
    while isinstance(cause, ActivityError) and cause.cause is not None:
        cause = cause.cause
    if isinstance(cause, ApplicationError):
        details = cause.details
        if details and isinstance(details[0], str):
            return details[0]
        return cause.message
    return "Unexpected error. The details are in the server logs."


@workflow.defn(name=NAME)
class EvaluateVendorWorkflow:
    def __init__(self) -> None:
        self._progress: dict[str, Any] = {
            "current_step": "Queued — starting shortly",
            "progress": 0,
        }

    @workflow.run
    async def run(self, inp: dict) -> dict:
        return await steps.run(self._call, self._report, describe, inp)

    @workflow.query
    def progress(self) -> dict:
        return dict(self._progress)

    async def _report(self, text: str, progress: int) -> None:
        # Steps run side by side: the bar never moves backwards
        if progress >= self._progress["progress"]:
            self._progress = {"current_step": text, "progress": progress}

    async def _call(self, name: str, *args: Any) -> Any:
        options = STEPS[name]
        return await workflow.execute_activity(
            name,
            args=list(args),
            start_to_close_timeout=options.timeout,
            schedule_to_close_timeout=options.total,
            heartbeat_timeout=HEARTBEAT if options.heartbeat else None,
            retry_policy=RetryPolicy(
                initial_interval=timedelta(seconds=2),
                backoff_coefficient=2.0,
                maximum_interval=options.longest_pause,
                maximum_attempts=options.attempts,
                non_retryable_error_types=NON_RETRYABLE,
            ),
        )
