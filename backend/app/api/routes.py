# backend/app/api/routes.py
"""
API Routes — Async Job Architecture
=====================================

THE BIG CHANGE FROM THE OLD VERSION:
    Before: POST /evaluate waited 2 minutes, then returned the result.
            If the connection dropped at minute 1:58, you got nothing.
            
    After:  POST /evaluate returns a job_id in < 100ms (202 Accepted).
            The pipeline runs as a background task.
            GET /jobs/{job_id} returns real-time status as the pipeline progresses.
            Result persists in PostgreSQL; the run itself is a durable
            workflow, so a restart resumes it (ADR 0049).

THE ASYNC JOB PATTERN:
    1. POST /evaluate
       → Creates a Job record in PostgreSQL (status: pending)
       → Starts EvaluateVendorWorkflow on Temporal (ADR 0049), or with
         WORKFLOW_ENGINE=inline the same steps as a background task
       → Returns { job_id, workflow_id, poll_url } immediately with HTTP 202

    2. A worker runs the workflow's steps (app/workflows)
       → Updates Job.status = "running"
       → Saves result when done (Job.status = "complete")
       → Saves error if it fails (Job.status = "failed")
       → A crashed worker's step is retried; finished steps are not rerun

    3. GET /jobs/{job_id} (called every 3 seconds from frontend)
       → Returns { status, progress, current_step } (live from the workflow)
       → When status == "complete", also returns { result }

REDIS INTEGRATION:
    Cert cache reads now go to Redis first (< 1ms) before Supabase (80ms).
    Write goes to both Redis and Supabase simultaneously.
    If Redis is down, falls back to Supabase automatically.
"""

import dataclasses
import json
import math
import re
import uuid
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import CurrentPrincipal, OrgId, Principal
from app.authz import require
from app.db.database import get_db
from app.db.models import Job
from app.db.repositories import (
    AuditRepository,
    EvaluationRepository,
    JobRepository,
    ping,
)
from app.llm import capacity
from app.log import get_logger
from app.services import (
    blobs,
    companies,
    evaluation_capacity,
    evaluation_jobs,
    idempotency,
    job_status,
    limits,
)
from app.services.companies.directory import host as identity_host
from app.services.companies.identity import UNLISTED, VendorIdentity
from app.settings import settings
from app.workflows import activities, lanes
from app.workflows import client as workflow_client
from app.workflows.activities import EvaluationInput

WORKFLOW_UNAVAILABLE = (
    "The evaluation service is unavailable (the workflow server could not be "
    "reached); try again shortly."
)

router = APIRouter()          # registered behind get_principal (main_api)
public_router = APIRouter()   # no sign-in: health checks only
log = get_logger(__name__)


# ─── Request Models ───────────────────────────────────────────────────────────

class ClientProfile(BaseModel):
    company_name:   str
    industry:       str
    contract_value: float
    contract_years: int
    risk_appetite:  str
    priorities:     list[str]
    dealbreakers:   list[str]
    nice_to_have:   list[str]


AGENT_WEIGHT_KEYS = ("financial", "compliance", "operational", "reputation", "strategic")
WEIGHT_SUM_TOLERANCE = 1e-3   # allows float rounding, e.g. 0.30+0.25+0.20+0.10+0.15


COMPANY_ID = re.compile(r"(wd:Q[1-9][0-9]{0,11}|sec:[0-9]{10}|lei:[A-Z0-9]{20})")
MAX_VENDOR_NAME = 200


class EvaluateRequest(BaseModel):
    vendor_name:    str
    # Which company (ADR 0024): an id from GET /companies/search, or
    # "unlisted". Left out, the name must match no listed company.
    company_id:     str | None = None
    # The vendor's website, for a vendor the directory has none for
    # (an unlisted one, usually): where its trust pages are read
    vendor_website: str | None = None
    client_profile: ClientProfile
    # Which queue and workers run it (ADR 0050): "interactive" when
    # someone is waiting, "bulk" for imports, "monitoring" for re-checks
    lane:           lanes.Lane = lanes.DEFAULT
    weights: dict[str, float] = {
        "financial":   0.30,
        "compliance":  0.25,
        "operational": 0.20,
        "reputation":  0.10,
        "strategic":   0.15,
    }

    @field_validator("vendor_name")
    @classmethod
    def _validate_vendor_name(cls, name: str) -> str:
        name = " ".join(name.split())
        if not name:
            raise ValueError("vendor_name must not be empty")
        if len(name) > MAX_VENDOR_NAME:
            raise ValueError(f"vendor_name must be at most {MAX_VENDOR_NAME} characters")
        return name

    @field_validator("company_id")
    @classmethod
    def _validate_company_id(cls, company_id: str | None) -> str | None:
        if company_id is None or company_id == UNLISTED or COMPANY_ID.fullmatch(company_id):
            return company_id
        raise ValueError(
            "company_id must be an id from GET /companies/search "
            f"(wd:Q…, sec:…, lei:…) or {UNLISTED!r}"
        )

    @field_validator("vendor_website")
    @classmethod
    def _validate_vendor_website(cls, website: str | None) -> str | None:
        if website is None or not website.strip():
            return None
        if len(website) > 2048 or not identity_host(website):
            raise ValueError("vendor_website must be a web address, e.g. https://www.example.com")
        return website.strip()

    @field_validator("weights")
    @classmethod
    def _validate_weights(cls, weights: dict[str, float]) -> dict[str, float]:
        """
        Weights must name exactly the five agents, each finite and >= 0, and
        sum to 1. Previously any dict was accepted: negative weights distorted
        the composite, totals != 1 put scores from different requests on
        different scales, and a misspelt key silently fell back to its default.
        """
        unknown = sorted(set(weights) - set(AGENT_WEIGHT_KEYS))
        missing = [k for k in AGENT_WEIGHT_KEYS if k not in weights]
        if unknown or missing:
            raise ValueError(
                f"weights must have exactly these keys: {list(AGENT_WEIGHT_KEYS)} "
                f"(unknown: {unknown}, missing: {missing})"
            )
        bad = {k: v for k, v in weights.items() if not math.isfinite(v) or v < 0}
        if bad:
            raise ValueError(f"weights must be finite and >= 0, got {bad}")
        total = sum(weights.values())
        if abs(total - 1.0) > WEIGHT_SUM_TOLERANCE:
            raise ValueError(f"weights must sum to 1.0, got {total:.4f}")
        return weights


# ─── The evaluation (ADR 0049) ────────────────────────────────────────────────
#
# WORKFLOW_ENGINE=temporal: POST /evaluate starts EvaluateVendorWorkflow and
# a worker runs its steps (app/workflows). WORKFLOW_ENGINE=inline: the same
# steps run here, after the response, as a background task.

def _workflow_input(
    job_id:        str,
    vendor:        VendorIdentity,
    client_profile: dict,
    weights:       dict,
    evaluation_id: str,
    org_id:        str,
    run_by:        str | None,
    hold:          capacity.Hold | None,
    lane:          str = lanes.DEFAULT,
) -> dict:
    hold = hold or capacity.Hold(evaluation_id, {})
    return EvaluationInput(
        job_id=job_id,
        evaluation_id=evaluation_id,
        org_id=org_id,
        vendor=vendor.as_dict(),
        client_profile=client_profile,
        weights=weights,
        run_by=run_by,
        hold={"hold_id": hold.hold_id, "requests": dict(hold.requests)},
        lane=lane,
    ).as_dict()


async def _run_evaluation_pipeline(
    job_id:        str,
    vendor:        VendorIdentity,
    client_profile: dict,
    weights:       dict,
    evaluation_id: str,
    org_id:        str,
    run_by:        str | None = None,
    hold:          capacity.Hold | None = None,
    lane:          str = lanes.DEFAULT,
) -> None:
    """
    The evaluation's workflow steps in this process (WORKFLOW_ENGINE=inline),
    for org_id: a background task outlives its request, so the org is
    passed in, not inherited. hold is the model capacity POST /evaluate
    secured; the last step gives back what is left of it, however the run
    ends (ADR 0021).
    """
    await activities.run_inline(_workflow_input(
        job_id, vendor, client_profile, weights, evaluation_id, org_id, run_by, hold,
        lane,
    ))


# ─── POST /evaluate — Returns 202 Immediately ────────────────────────────────

@router.post("/evaluate", dependencies=[require("can_run")])
async def evaluate_vendor(
    request:          EvaluateRequest,
    background_tasks: BackgroundTasks,
    org_id:           OrgId,
    principal:        CurrentPrincipal,
    db:               AsyncSession = Depends(get_db),
    idempotency_key:  Annotated[str | None, Header(alias=idempotency.HEADER)] = None,
):
    """
    Submit a vendor evaluation request.

    RETURNS IMMEDIATELY with job_id (202 Accepted).
    The 2-minute pipeline runs in the background.
    Follow GET /jobs/{job_id}/events (or poll GET /jobs/{job_id}) for
    status and result.

    An Idempotency-Key header makes a repeat of the same request, for 24
    hours, return the first one's response instead of starting another
    evaluation (ADR 0051).

    WHY 202 AND NOT 200?
        HTTP 200 means "I finished the work."
        HTTP 202 means "I accepted your request and am working on it."
        The work is not done when this endpoint responds — hence 202.
        This is the correct semantics, not pedantry.
    """
    if idempotency_key is None:
        return await _evaluate(request, background_tasks, org_id, principal, db)
    try:
        idempotency.check(idempotency_key)
    except idempotency.InvalidKey as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    # Checked before anything else: a repeat costs nothing
    request_hash = idempotency.body_hash(request.model_dump(mode="json"))
    try:
        seen = await idempotency.begin(org_id, principal.user_id, idempotency_key, request_hash)
    except idempotency.InProgress as e:
        raise HTTPException(status_code=409, detail=str(e), headers={"Retry-After": "1"}) from e
    except idempotency.Mismatch as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    if isinstance(seen, idempotency.Replay):
        return JSONResponse(
            status_code=seen.status,
            content=seen.body,
            headers={"Idempotent-Replayed": "true"},
        )

    try:
        response = await _evaluate(request, background_tasks, org_id, principal, db)
    except BaseException:
        # Refused (429, 503, 409…): a retry with this key may run
        if seen is not None:
            await idempotency.release(seen)
        raise
    if seen is not None:
        await idempotency.complete(seen, response.status_code, json.loads(bytes(response.body)))
    return response


async def _evaluate(
    request:          EvaluateRequest,
    background_tasks: BackgroundTasks,
    org_id:           str,
    principal:        Principal,
    db:               AsyncSession,
) -> JSONResponse:
    # Which company, before anything is spent on it: a request that does
    # not say, or names one that does not exist, costs no capacity
    vendor = await _identify_vendor(request, db)

    # Random UUIDs: public ids must not be guessable (the org filter is the
    # guard, this is defence in depth)
    job_id        = str(uuid.uuid4())
    evaluation_id = str(uuid.uuid4())

    # Can the model provider finish it? Secured before the per-org limits,
    # so a refusal here costs the org nothing (ADR 0021)
    plan = await evaluation_capacity.secure(evaluation_id)
    if not plan.ok:
        raise HTTPException(
            status_code=503,
            detail=evaluation_capacity.refusal(plan),
            headers={"Retry-After": str(plan.retry_after)},
        )
    try:
        return await _accept_evaluation(
            request, vendor, background_tasks, org_id, principal, db,
            job_id, evaluation_id, plan.hold,
        )
    except BaseException:
        # Not queued (over the org's limits, or the job could not be
        # saved): the requests held for it go back at once
        await capacity.release(plan.hold)
        raise


async def _identify_vendor(request: EvaluateRequest, db: AsyncSession) -> VendorIdentity:
    """
    The company the request is about (ADR 0024), or an HTTP error that
    says what to send instead. Nothing is guessed.
    """
    try:
        vendor = await companies.identify(db, request.vendor_name, request.company_id)
    except companies.ChoiceRequired as e:
        # Not a malformed request: a name that means several companies,
        # or one the caller may not mean. The caller picks.
        raise HTTPException(
            status_code=409,
            detail={
                "error": "company_choice_required",
                "message": str(e),
                "candidates": e.candidates,
            },
        ) from e
    except (companies.UnknownCompany, companies.NameMismatch) as e:
        raise HTTPException(
            status_code=422,
            detail=[{"loc": ["body", "company_id"], "msg": str(e), "type": "value_error"}],
        ) from e
    except companies.DirectoryNotReady as e:
        raise HTTPException(
            status_code=503,
            detail="The company directory has not been loaded yet "
                   "(make companies-refresh); try again in a few minutes.",
            headers={"Retry-After": "300"},
        ) from e
    except companies.gleif.Unavailable as e:
        raise HTTPException(
            status_code=503,
            detail="The registered-company service (GLEIF) is unavailable; try again shortly.",
            headers={"Retry-After": "60"},
        ) from e

    if request.vendor_website:
        given = identity_host(request.vendor_website)
        if vendor.domain and given != vendor.domain:
            raise HTTPException(
                status_code=422,
                detail=[{
                    "loc": ["body", "vendor_website"],
                    "msg": f"the directory gives {vendor.name}'s website as {vendor.domain}; "
                           "leave vendor_website out",
                    "type": "value_error",
                }],
            )
        vendor = dataclasses.replace(vendor, domain=given)
    return vendor


async def _accept_evaluation(
    request:          EvaluateRequest,
    vendor:           VendorIdentity,
    background_tasks: BackgroundTasks,
    org_id:           str,
    principal:        Principal,
    db:               AsyncSession,
    job_id:           str,
    evaluation_id:    str,
    hold:             capacity.Hold,
):
    vendor_name    = vendor.name
    client_profile = request.client_profile.model_dump()
    weights        = request.weights

    # Per-org limits (ADR 0017): today's model-token budget, then one
    # token from the evaluations-per-hour bucket
    verdict = await limits.check_evaluation(principal.org_id)
    if not verdict.allowed:
        raise HTTPException(
            status_code=429,
            detail=verdict.detail,
            headers={"Retry-After": str(verdict.retry_after)},
        )

    # Create the job record immediately
    # This persists in PostgreSQL before the background task starts.
    # If the server restarts after this point but before completion,
    # the job record survives and shows status "pending" or "running".
    new_job = Job(
        job_id       = job_id,
        run_by       = principal.user_id,   # can never decide on it (ADR 0014)
        vendor_name  = vendor_name,
        status       = "pending",
        current_step = "Queued — starting shortly",
        progress     = 0,
    )
    JobRepository(db).add(new_job)   # stamps the caller's org
    await AuditRepository(db).record(
        actor=principal.user_id,
        action="evaluation.requested",
        target_type="job",
        target_id=job_id,
        details={
            "vendor_name": vendor_name,
            "company_id": vendor.company_id,
            "identity_kind": vendor.kind,
            "evaluated_for": request.client_profile.company_name,
        },
    )
    await db.commit()

    if settings.workflow_engine == "temporal":
        # A durable workflow: a worker runs it, and a restart of either
        # resumes it from its last finished step (ADR 0049)
        try:
            workflow_id = await workflow_client.start(_workflow_input(
                job_id, vendor, client_profile, weights, evaluation_id,
                org_id, principal.user_id, hold, request.lane,
            ))
        except workflow_client.Unavailable as e:
            await evaluation_jobs.fail(db, job_id, WORKFLOW_UNAVAILABLE)
            raise HTTPException(
                status_code=503,
                detail=WORKFLOW_UNAVAILABLE,
                headers={"Retry-After": "30"},
            ) from e
    else:
        # The same steps in this process, after the response is sent
        workflow_id = None
        background_tasks.add_task(
            _run_evaluation_pipeline,
            job_id        = job_id,
            vendor        = vendor,
            client_profile = client_profile,
            weights       = weights,
            evaluation_id = evaluation_id,
            org_id        = org_id,
            run_by        = principal.user_id,
            hold          = hold,
            lane          = request.lane,
        )

    # Return 202 — the job ID is how the client tracks progress
    return JSONResponse(
        status_code=202,
        content={
            "job_id":        job_id,
            "evaluation_id": evaluation_id,
            "vendor_name":   vendor_name,
            "vendor_identity": vendor.as_dict(),
            "status":        "pending",
            "workflow_id":   workflow_id,
            "message":       "Evaluation started. Follow /api/v1/jobs/{job_id}/events for progress.",
            "poll_url":      f"/api/v1/jobs/{job_id}",
            "events_url":    f"/api/v1/jobs/{job_id}/events",
        }
    )


# ─── GET /jobs/{job_id} — Poll for Status ────────────────────────────────────

@router.get("/jobs/{job_id}", dependencies=[require("can_view")])
async def get_job_status(
    job_id: str,
    db:     AsyncSession = Depends(get_db),
):
    """
    Get the current status of an evaluation job.

    Another org's job is 404, exactly like a job that doesn't exist.

    When status == "complete", the full evaluation result is in response.result.
    When status == "failed", the error message is in response.error.
    GET /jobs/{job_id}/events streams the same object each time it changes
    (app/api/job_events.py); this is for one look, or a client that can't
    read a stream.
    """
    status = await job_status.snapshot(db, job_id)
    if status is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return status


# ─── GET /companies/search ────────────────────────────────────────────────────

@router.get("/companies/search", dependencies=[require("can_view")])
async def search_companies(db: Annotated[AsyncSession, Depends(get_db)], q: str = ""):
    """
    Candidates for the company picker (ADR 0023): listed companies from the
    directory (Wikidata and the SEC), best match first, then registered
    companies from GLEIF. Public reference data: the same for every org.

    Each candidate keeps the old fields (name, ticker, cik) for the current
    form, plus company_id, which identifies it exactly.
    """
    result = await companies.search(db, q)
    for c in result["companies"]:
        primary = c.get("primary_listing") or (c["listings"][0] if c["listings"] else None)
        c["ticker"] = primary["ticker"] if primary else ""
        c["cik"] = c.get("cik") or ""
    return result


@router.get("/companies/{company_id}", dependencies=[require("can_view")])
async def get_company(company_id: str, db: Annotated[AsyncSession, Depends(get_db)]):
    """One company by the id the picker returned; 404 if there is none."""
    try:
        company = await companies.get(db, company_id)
    except companies.gleif.Unavailable as e:
        raise HTTPException(
            status_code=503, detail="The company register (GLEIF) is unavailable; try again."
        ) from e
    if company is None:
        raise HTTPException(status_code=404, detail="No such company")
    return company


# ─── GET /evaluations ─────────────────────────────────────────────────────────

MAX_LIST_LIMIT = 100   # list endpoints return full rows; keep responses bounded


@router.get("/evaluations", dependencies=[require("can_view")])
async def list_evaluations(
    limit: int = Query(20, ge=1, le=MAX_LIST_LIMIT),
    db:    AsyncSession = Depends(get_db),
):
    """The caller's org's evaluations, newest first."""
    rows = await EvaluationRepository(db).recent(limit)
    return {"evaluations": [row.to_dict() for row in rows]}


# ─── GET /evaluations/{evaluation_id}/report ─────────────────────────────────
# IMPORTANT: this route must come BEFORE /{evaluation_id}
# Otherwise FastAPI matches "report" as an evaluation_id parameter

@router.get("/evaluations/{evaluation_id}/report", dependencies=[require("can_view")])
async def get_evaluation_report(
    evaluation_id: str,
    db:            AsyncSession = Depends(get_db),
):
    """Full structured report with per-agent reasoning and evidence."""
    row = await EvaluationRepository(db).get(evaluation_id)
    if not row:
        raise HTTPException(status_code=404, detail="Evaluation not found")

    agent_outputs = await blobs.column_or_blob(row.agent_outputs, row.agent_outputs_key) or {}
    agent_breakdown = {}
    for agent_name in ["financial", "compliance", "operational", "reputation", "strategic"]:
        output = agent_outputs.get(agent_name)
        if not output:
            agent_breakdown[agent_name] = {"status": "not run"}
            continue
        agent_breakdown[agent_name] = {
            "score":       output.get("score"),
            "confidence":  output.get("confidence"),
            "explanation": output.get("explanation"),
            "reasoning":   output.get("reasoning"),
            "evidence":    output.get("evidence", []),
            "red_flags":   output.get("red_flags", []),
            "model":       output.get("model"),
            "prompts":     output.get("prompts"),
        }

    return {
        "evaluation_id":    row.evaluation_id,
        "vendor_name":      row.vendor_name,
        "evaluated_for":    row.company_name,
        "created_at":       row.created_at.isoformat(),
        "recommendation":   row.recommendation,
        "scores": {
            "composite":  row.composite_score,
            "risk":       row.risk_score,
            "fit":        row.fit_score,
            "confidence": row.confidence,
        },
        "agent_breakdown":  agent_breakdown,
        "red_flags":        row.red_flags,
        "full_explanation": row.final_explanation,
        "weights_used":     row.weights,
        "prompt_hash":      row.prompt_hash,
        "model_id":         row.model_id,
    }


# ─── GET /evaluations/{evaluation_id} ────────────────────────────────────────

@router.get("/evaluations/{evaluation_id}", dependencies=[require("can_view")])
async def get_evaluation(evaluation_id: str,
                         db: AsyncSession = Depends(get_db)):
    """Returns one evaluation summary by ID; another org's is 404."""
    row = await EvaluationRepository(db).get(evaluation_id)
    if not row:
        raise HTTPException(status_code=404, detail="Evaluation not found")
    return row.to_dict()


# ─── GET /jobs ────────────────────────────────────────────────────────────────

@router.get("/jobs", dependencies=[require("can_view")])
async def list_jobs(
    limit: int = Query(20, ge=1, le=MAX_LIST_LIMIT),
    db: AsyncSession = Depends(get_db),
):
    """The caller's org's recent jobs, newest first."""
    jobs = await JobRepository(db).recent(limit)
    return {"jobs": [j.to_status_dict() for j in jobs]}


# ─── GET /rag/stats ───────────────────────────────────────────────────────────

@router.get("/rag/stats", dependencies=[require("can_view")])
async def rag_stats(org_id: OrgId):
    """Collection sizes; past evaluations counted for the caller's org only."""
    from app.services.rag_service import get_collection_stats
    return await get_collection_stats(org_id=org_id)


# ─── GET /health (enhanced) ───────────────────────────────────────────────────

@public_router.get("/health")
async def health(db: AsyncSession = Depends(get_db)):
    """
    Enhanced health check including Redis and database status.
    Called by monitoring systems and the CI/CD pipeline.
    """
    from app.services.cache import redis_health

    redis_status = await redis_health()

    # Quick DB check
    try:
        await ping(db)
        db_status = "healthy"
    except Exception as e:
        db_status = f"error: {e}"

    return {
        "status":   "ok",
        "database": db_status,
        "redis":    redis_status,
        "version":  "2.0.0",   # Bumped for async job architecture
    }
