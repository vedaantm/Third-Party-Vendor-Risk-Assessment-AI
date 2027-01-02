# backend/app/workflows/activities.py

"""
The evaluation's steps as activities (ADR 0049). The Temporal worker runs
them for EvaluateVendorWorkflow; run_inline() runs the same functions in
the API process when WORKFLOW_ENGINE=inline.

Every activity:
  - takes and returns plain JSON (what Temporal stores in the workflow's
    history), so both engines hand the next step exactly the same data;
  - runs for the job's org: its log lines, the tenant every repository
    reads (ADR 0011), its model-token meter (ADR 0017) and the model
    capacity the request secured (ADR 0021);
  - is safe to run again: readers only read, and the writers
    (evaluation_jobs) write the same row again rather than a second one;
  - sends heartbeats while it runs, so a worker that dies is noticed
    within HEARTBEAT_SECONDS and the step is retried on another.

inp, the workflow's input, is EvaluationInput.as_dict():
  job_id, evaluation_id, org_id, run_by, vendor (VendorIdentity.as_dict()),
  client_profile, weights, hold ({"hold_id", "requests"}), lane
  (workflows/lanes.py; missing from a workflow started before lanes).
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from functools import wraps
from typing import Any

import structlog
from temporalio import activity
from temporalio.exceptions import ApplicationError

from app.db import tenant
from app.db.database import AsyncSessionLocal
from app.llm import capacity, gateway, ratelimit
from app.llm.errors import describe_failure
from app.log import get_logger
from app.orchestrator import pipeline
from app.orchestrator.sources import LiveSource, plain
from app.services import evaluation_jobs, limits
from app.services.companies.identity import VendorIdentity
from app.services.documents import pipeline as document_pipeline
from app.settings import settings
from app.workflows import lanes, steps

log = get_logger(__name__)

HEARTBEAT_SECONDS = 10
# Inline engine: how often a job with no free place asks again
SLOT_RETRY_SECONDS = 5.0


@dataclass
class EvaluationInput:
    job_id: str
    evaluation_id: str
    org_id: str
    vendor: dict
    client_profile: dict
    weights: dict
    run_by: str | None = None
    hold: dict = field(default_factory=dict)
    lane: str = lanes.DEFAULT

    def as_dict(self) -> dict:
        return plain(asdict(self))


def _hold(inp: dict) -> capacity.Hold:
    held = inp.get("hold") or {}
    return capacity.Hold(
        held.get("hold_id") or inp["evaluation_id"], dict(held.get("requests") or {})
    )


@asynccontextmanager
async def _heartbeats() -> AsyncIterator[None]:
    """Inside a Temporal activity, a heartbeat every HEARTBEAT_SECONDS; elsewhere nothing."""
    if not activity.in_activity():
        yield
        return

    async def beat() -> None:
        while True:
            activity.heartbeat()
            await asyncio.sleep(HEARTBEAT_SECONDS)

    task = asyncio.create_task(beat())
    try:
        yield
    finally:
        task.cancel()


def step(name: str, models: bool = False) -> Callable:
    """
    An activity named name, run for inp's org. models: it may call a
    model, so its tokens are metered and its requests spent from the hold.
    """

    def decorate(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        @wraps(fn)
        async def run(inp: dict, *args: Any) -> Any:
            org_id = inp["org_id"]
            with (
                structlog.contextvars.bound_contextvars(
                    job_id=inp["job_id"],
                    vendor=inp["vendor"].get("name"),
                    company_id=inp["vendor"].get("company_id"),
                    org_id=org_id,
                    step=name,
                ),
                tenant.tenant_scope(org_id),
                ratelimit.lane_scope(inp.get("lane")),
            ):
                try:
                    async with _heartbeats():
                        if not models:
                            return plain(await fn(inp, *args))
                        async with (
                            capacity.spending(_hold(inp)),
                            limits.metering(org_id),
                        ):
                            return plain(await fn(inp, *args))
                except Exception as e:
                    if not activity.in_activity():
                        raise  # inline: the caller describes it
                    if isinstance(e, lanes.SlotBusy):
                        # Waiting its turn, not failing: Temporal asks again
                        raise ApplicationError(str(e), type="SlotBusy") from e
                    # The readable reason travels with the failure, worked
                    # out here where the exception's type is known
                    log.warning("step.failed", error=f"{type(e).__name__}: {e}"[:300])
                    raise ApplicationError(
                        str(e), describe_failure(e), type=type(e).__name__
                    ) from e

        return activity.defn(name=name)(run)

    return decorate


def _vendor(inp: dict) -> VendorIdentity:
    return VendorIdentity.from_dict(inp["vendor"])


def _source(db: Any) -> LiveSource:
    async def read_cache(name: str) -> dict | None:
        return await evaluation_jobs.read_cert_cache(name, db)

    async def write_cache(name: str, found: dict) -> None:
        await evaluation_jobs.write_cert_cache(name, found, db)
        await db.commit()

    return LiveSource(read_cache=read_cache, write_cache=write_cache)


async def _give_back_slot(inp: dict) -> None:
    if "lane" in inp:
        await lanes.give_back(inp["org_id"], inp["lane"], inp["job_id"])


# ─── The activities ───────────────────────────────────────────────────────────


@step("acquire_slot")
async def acquire_slot(inp: dict) -> None:
    """
    One of the org's places in the job's lane (ADR 0050), or SlotBusy:
    the org already runs its most evaluations there.
    """
    if not await lanes.take(inp["org_id"], inp["lane"], inp["job_id"]):
        raise lanes.SlotBusy(
            f"{settings.org_max_running_evaluations} evaluations of this "
            f"organisation are already running in the {inp['lane']} lane"
        )


@step("resolve_entity")
async def resolve_entity(inp: dict) -> dict:
    """
    The company the API resolved (ADR 0024). The directory lookup happens
    in the request, where an ambiguous name can still be answered with
    409; this step marks the job running and fixes the identity in the
    workflow's history, so a retried or resumed evaluation reads exactly
    the company the user chose, even if the directory is refreshed since.
    """
    vendor = _vendor(inp)
    log.info("job.started")
    async with AsyncSessionLocal() as db:
        await evaluation_jobs.update_job(
            inp["job_id"],
            db,
            status="running",
            current_step="Starting evaluation",
            progress=2,
        )
    return vendor.as_dict()


@step("fetch_financials")
async def fetch_financials(inp: dict) -> dict:
    return await pipeline.read_financials(LiveSource(shared_cache=True), _vendor(inp))


@step("ofac_screen")
async def ofac_screen(inp: dict, financial_data: dict) -> dict:
    industry = pipeline.industry_of(financial_data, inp["client_profile"])
    return await pipeline.read_compliance(
        LiveSource(shared_cache=True), _vendor(inp).name, industry
    )


@step("discover_certs", models=True)
async def discover_certs(inp: dict) -> dict:
    async with AsyncSessionLocal() as db:
        return await pipeline.read_certifications(_source(db), _vendor(inp))


@step("prepare_context")
async def prepare_context(
    inp: dict, financial_data: dict, compliance_data: dict, certifications: dict
) -> dict:
    """The injection screen and the RAG context; then the agents' shared state."""
    vendor = _vendor(inp)
    collected = await pipeline.prepare(
        LiveSource(),
        vendor,
        inp["client_profile"],
        inp["org_id"],
        financial_data,
        compliance_data,
        certifications,
    )
    state = pipeline.build_state(
        collected,
        vendor.name,
        inp["client_profile"],
        inp["weights"],
        inp["evaluation_id"],
    )
    return {"collected": asdict(collected), "state": state}


@step("run_agent", models=True)
async def run_agent(inp: dict, name: str, state: dict) -> dict:
    """One specialist agent. It never fails the evaluation: a failure is its error."""
    with gateway.served() as served:
        result, error = await pipeline.run_agent(name, state)
    if result is not None:
        result = gateway.mark(result, served)
    return {"result": result, "error": error}


@step("meta_decide", models=True)
async def meta_decide(inp: dict, prepared: dict, outputs: dict) -> dict:
    agent_results = {name: out["result"] for name, out in outputs.items()}
    agent_errors = {name: out["error"] for name, out in outputs.items() if out["error"]}
    meta, response = await pipeline.decide(
        prepared["state"],
        prepared["collected"]["vendor"],
        agent_results,
        agent_errors,
        _vendor(inp).name,
        inp["evaluation_id"],
    )
    return {"meta": meta, "response": response, "agent_results": agent_results}


@step("persist")
async def persist(inp: dict, prepared: dict, decided: dict) -> None:
    async with AsyncSessionLocal() as db:
        await evaluation_jobs.persist(
            db,
            job_id=inp["job_id"],
            evaluation_id=inp["evaluation_id"],
            run_by=inp.get("run_by"),
            vendor_name=_vendor(inp).name,
            client_profile=inp["client_profile"],
            weights=inp["weights"],
            vendor_identity=prepared["collected"]["vendor"],
            agent_results=decided["agent_results"],
            meta=decided["meta"],
            response=decided["response"],
            org_id=inp["org_id"],
        )
    await capacity.release(_hold(inp))
    await _give_back_slot(inp)


@step("mark_failed")
async def mark_failed(inp: dict, error: str) -> None:
    log.warning("job.failure_recorded", error=error)
    try:
        async with AsyncSessionLocal() as db:
            await evaluation_jobs.fail(db, inp["job_id"], error)
    finally:
        await capacity.release(_hold(inp))
        await _give_back_slot(inp)


# ─── Document parsing (ParseDocumentWorkflow, ADR 0050) ───────────────────────


@activity.defn(name="parse_document")
async def parse_document(document_id: str, org_id: str) -> None:
    with structlog.contextvars.bound_contextvars(
        document_id=document_id, org_id=org_id, step="parse_document"
    ):
        async with _heartbeats():
            await document_pipeline.parse_document(document_id, org_id)


@activity.defn(name="document_interrupted")
async def document_interrupted(document_id: str, org_id: str) -> None:
    await document_pipeline.mark_interrupted(document_id, org_id)


DOCUMENT_ACTIVITIES = [parse_document, document_interrupted]


ACTIVITIES = {
    "acquire_slot": acquire_slot,
    "resolve_entity": resolve_entity,
    "fetch_financials": fetch_financials,
    "ofac_screen": ofac_screen,
    "discover_certs": discover_certs,
    "prepare_context": prepare_context,
    "run_agent": run_agent,
    "meta_decide": meta_decide,
    "persist": persist,
    "mark_failed": mark_failed,
}


# ─── The inline engine ────────────────────────────────────────────────────────


async def run_inline(inp: dict) -> dict | None:
    """
    The workflow's steps in this process (WORKFLOW_ENGINE=inline): the
    same activities in the same order, with progress written to the job
    row. A failure is recorded on the job, never raised.
    """
    job_id = inp["job_id"]
    shown = {"progress": 0}

    async def call(name: str, *args: Any) -> Any:
        while True:
            try:
                return await ACTIVITIES[name](*args)
            except lanes.SlotBusy:
                # What Temporal's retry does for the worker: wait a turn
                await asyncio.sleep(SLOT_RETRY_SECONDS)

    async def report(text: str, progress: int) -> None:
        # Steps run side by side: the bar never moves backwards
        if progress < shown["progress"]:
            return
        shown["progress"] = progress
        with tenant.tenant_scope(inp["org_id"]):
            async with AsyncSessionLocal() as db:
                await evaluation_jobs.update_job(
                    job_id, db, current_step=text, progress=progress
                )

    try:
        return await steps.run(call, report, describe_failure, inp)
    except Exception as e:
        log.exception("job.failed", job_id=job_id, error=f"{type(e).__name__}: {e}")
        return None
