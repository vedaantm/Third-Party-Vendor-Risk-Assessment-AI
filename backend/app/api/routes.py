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
            Result persists in PostgreSQL — survives server restarts.

THE ASYNC JOB PATTERN:
    1. POST /evaluate
       → Creates a Job record in PostgreSQL (status: pending)
       → Starts _run_evaluation_pipeline() as background task
       → Returns { job_id, poll_url } immediately with HTTP 202

    2. Background task runs (_run_evaluation_pipeline)
       → Updates Job.status = "running"
       → Updates Job.progress + Job.current_step at each stage
       → Saves result when done (Job.status = "complete")
       → Saves error if it fails (Job.status = "failed")

    3. GET /jobs/{job_id} (called every 3 seconds from frontend)
       → Returns { status, progress, current_step }
       → When status == "complete", also returns { result }

REDIS INTEGRATION:
    Cert cache reads now go to Redis first (< 1ms) before Supabase (80ms).
    Write goes to both Redis and Supabase simultaneously.
    If Redis is down, falls back to Supabase automatically.
"""

import dataclasses
import math
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated

import structlog
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import CurrentPrincipal, OrgId, Principal
from app.authz import require
from app.db import tenant
from app.db.database import AsyncSessionLocal, get_db
from app.db.models import CertCache, Evaluation, Job
from app.db.repositories import (
    AuditRepository,
    CertCacheRepository,
    EvaluationRepository,
    JobRepository,
    ping,
)
from app.llm import capacity
from app.llm.errors import describe_failure
from app.log import get_logger
from app.orchestrator import pipeline
from app.orchestrator.sources import LiveSource
from app.services import companies, evaluation_capacity, limits

# Redis cache layer — gracefully falls back to Supabase if Redis is down
from app.services.cache import (
    cert_cache_key,
    get_cert_cache_redis,
    set_cert_cache_redis,
)
from app.services.companies.directory import host as identity_host
from app.services.companies.identity import UNLISTED, VendorIdentity
from app.services.rag_service import store_evaluation
from app.settings import settings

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


# ─── Cache Helpers (Three-Tier: Redis → Supabase → Pipeline) ─────────────────

CERT_CACHE_TTL_DAYS = 7

def _parse_cert_cache_valid_after(raw: str | None) -> datetime | None:
    """
    CERT_CACHE_VALID_AFTER (env, ISO date or datetime, UTC if no offset):
    Supabase cert_cache rows cached before this instant are treated as
    expired. Set it to the deploy date whenever cert discovery logic changes
    in a way that invalidates cached results. Unset → no cutoff.

    An unparseable value fails at startup rather than being silently ignored.
    """
    if not raw or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip())
    except ValueError as e:
        raise ValueError(
            f"CERT_CACHE_VALID_AFTER={raw!r} is not an ISO date/datetime "
            f"(expected e.g. 2026-10-20 or 2026-10-20T09:00:00+00:00)"
        ) from e
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


# DEPLOY NOTE — a change to cert discovery or registry name matching bumps
# CERT_CACHE_VERSION in app/services/cache.py: it is part of the key in
# both tiers, so results from the old logic are never read again. Rows
# under old keys are left behind; DELETE FROM cert_cache WHERE vendor_name
# NOT LIKE 'v<N>:%' clears them. CERT_CACHE_VALID_AFTER remains for
# expiring rows of the current version.
CERT_CACHE_VALID_AFTER = _parse_cert_cache_valid_after(
    settings.cert_cache_valid_after
)


async def _read_cert_cache(cache_key: str, db: AsyncSession) -> dict | None:
    """
    Three-tier cert cache read:
        Tier 1: Redis       (< 1ms, in-memory)
        Tier 2: Supabase    (80ms, PostgreSQL)
        Tier 3: None        (must run the discovery pipeline)

    BEFORE: every read went to Supabase = 80ms network round trip
    AFTER:  Redis hit = < 1ms (60-100x faster)
    """
    # Tier 1: Try Redis first (fast path)
    redis_result = await get_cert_cache_redis(cache_key)
    if redis_result is not None:
        return redis_result

    # Tier 2: Try Supabase (persistent fallback)
    key = cert_cache_key(cache_key)
    row = await CertCacheRepository(db).get(key)

    if not row:
        return None   # Cache miss — must run pipeline

    cached_at = row.cached_at.replace(tzinfo=UTC)
    if CERT_CACHE_VALID_AFTER and cached_at < CERT_CACHE_VALID_AFTER:
        log.info("cert_cache.stale", cache_key=cache_key, reason="before_valid_after")
        return None

    age = datetime.now(UTC) - cached_at
    if age > timedelta(days=CERT_CACHE_TTL_DAYS):
        log.info("cert_cache.expired", cache_key=cache_key, age_days=age.days)
        return None

    log.info("cert_cache.db_hit", cache_key=cache_key, age_days=age.days)

    # Found in Supabase — warm the Redis cache for next time
    cert_data = {
        "certifications_found":            row.certifications_found or [],
        "certification_evidence_tiers":    row.certification_evidence_tiers or {},
        "regulatory_frameworks_disclosed": row.regulatory_frameworks_disclosed or [],
        "evidence":                        row.evidence or [],
        "sources_checked":                 row.sources_checked or [],
        "edgar_cik":                       row.edgar_cik,
    }
    await set_cert_cache_redis(cache_key, cert_data)   # Warm Redis for next read
    return cert_data


async def _write_cert_cache(cache_key: str, cert_result: dict, db: AsyncSession) -> None:
    """
    Write cert result to both Redis (fast) and Supabase (persistent).
    Both caches are always in sync.
    """
    # Write to Redis first (fast)
    await set_cert_cache_redis(cache_key, cert_result)

    # Write to Supabase (persistent backup)
    key = cert_cache_key(cache_key)
    cache = CertCacheRepository(db)
    row = await cache.get(key)

    if row:
        row.certifications_found            = cert_result.get("certifications_found", [])
        row.certification_evidence_tiers    = cert_result.get("certification_evidence_tiers", {})
        row.regulatory_frameworks_disclosed = cert_result.get("regulatory_frameworks_disclosed", [])
        row.evidence                        = cert_result.get("evidence", [])
        row.sources_checked                 = cert_result.get("sources_checked", [])
        row.edgar_cik                       = cert_result.get("edgar_cik")
        row.cached_at                       = datetime.now(UTC)
    else:
        cache.add(CertCache(
            vendor_name                     = key,
            certifications_found            = cert_result.get("certifications_found", []),
            certification_evidence_tiers    = cert_result.get("certification_evidence_tiers", {}),
            regulatory_frameworks_disclosed = cert_result.get("regulatory_frameworks_disclosed", []),
            evidence                        = cert_result.get("evidence", []),
            sources_checked                 = cert_result.get("sources_checked", []),
            edgar_cik                       = cert_result.get("edgar_cik"),
        ))

    await db.flush()
    log.info("cert_cache.written", cache_key=cache_key)


# ─── Job Status Helpers ───────────────────────────────────────────────────────

async def _update_job(
    job_id:       str,
    db:           AsyncSession,
    status:       str | None = None,
    current_step: str | None = None,
    progress:     int | None = None,
    result:       dict | None = None,
    error:        str | None = None,
) -> None:
    """
    Update a job's status in PostgreSQL.
    Called at each meaningful step of the pipeline so the frontend
    always has current state to display.

    Example calls throughout the pipeline:
        await _update_job(job_id, db, current_step="Scraping financial data", progress=5)
        await _update_job(job_id, db, current_step="Running compliance agent", progress=52)
        await _update_job(job_id, db, status="complete", progress=100, result=response_data)
    """
    updates = {"updated_at": datetime.now(UTC)}
    if status       is not None: updates["status"]       = status
    if current_step is not None: updates["current_step"] = current_step
    if progress     is not None: updates["progress"]     = progress
    if result       is not None: updates["result"]       = result
    if error        is not None: updates["error"]        = error

    await JobRepository(db).update(job_id, **updates)
    await db.commit()


# ─── The Evaluation Pipeline (Background Task) ────────────────────────────────

async def _run_evaluation_pipeline(
    job_id:        str,
    vendor:        VendorIdentity,
    client_profile: dict,
    weights:       dict,
    evaluation_id: str,
    org_id:        str,
    run_by:        str | None = None,
    hold:          capacity.Hold | None = None,
) -> None:
    """
    Runs the pipeline for org_id: bound to every log line, and the tenant
    context every repository reads (ADR 0011). A background task outlives
    its request, so the org is passed in, not inherited. hold is the model
    capacity POST /evaluate secured; it is spent as requests are made and
    released at the end, however the run ends (ADR 0021).
    """
    hold = hold or capacity.Hold(evaluation_id, {})
    with (
        structlog.contextvars.bound_contextvars(
            job_id=job_id, vendor=vendor.name, company_id=vendor.company_id, org_id=org_id
        ),
        tenant.tenant_scope(org_id),
    ):
        log.info("job.started")
        async with (
            capacity.holding(hold),
            limits.metering(org_id),  # model tokens count against the org (ADR 0017)
        ):
            await _run_pipeline_steps(job_id, vendor, client_profile,
                                      weights, evaluation_id, org_id, run_by)


async def _run_pipeline_steps(
    job_id:        str,
    vendor:        VendorIdentity,
    client_profile: dict,
    weights:       dict,
    evaluation_id: str,
    org_id:        str,
    run_by:        str | None = None,
) -> None:
    """
    The full evaluation pipeline — now runs as a background task.

    KEY DIFFERENCES FROM THE OLD SYNCHRONOUS VERSION:
        1. Runs independently of the HTTP request that created it
        2. Updates Job status at each step → real progress on frontend
        3. Catches ALL exceptions → failures are recorded, never silently lost
        4. Has its own database session (background tasks need their own)
        5. Uses the three-tier cert cache (Redis → Supabase → Pipeline)

    This function is called by POST /evaluate and runs in the background.
    The HTTP response (202) was already sent before this starts.
    """
    # Background tasks need their own database session.
    # The request's session has already been closed by the time this runs.
    async with AsyncSessionLocal() as db:
        try:
            await _update_job(job_id, db, status="running",
                              current_step="Starting evaluation", progress=2)

            async def step(text: str, progress: int) -> None:
                await _update_job(job_id, db, current_step=text, progress=progress)

            async def read_cache(name: str) -> dict | None:
                return await _read_cert_cache(name, db)

            async def write_cache(name: str, found: dict) -> None:
                await _write_cert_cache(name, found, db)

            # Collect, then assess: the same two calls the eval harness
            # replays from a snapshot (ADR 0022)
            source = LiveSource(read_cache=read_cache, write_cache=write_cache)
            vendor_name = vendor.name
            collected = await pipeline.collect(source, vendor, client_profile, org_id, step)
            outcome = await pipeline.assess(
                collected, vendor_name, client_profile, weights, evaluation_id, step
            )
            meta_result, agent_results = outcome.meta, outcome.agent_results
            response_data = outcome.response

            # ── Persist evaluation ────────────────────────────────────────────
            await step("Saving evaluation results", 96)

            def safe_score(agent_name):
                r = agent_results.get(agent_name)
                return r.get("score") if r else None

            eval_row = Evaluation(
                evaluation_id=     evaluation_id,
                run_by=            run_by,
                vendor_name=       vendor_name,
                company_name=      client_profile["company_name"],
                financial_score=   safe_score("financial"),
                compliance_score=  safe_score("compliance"),
                operational_score= safe_score("operational"),
                reputation_score=  safe_score("reputation"),
                strategic_score=   safe_score("strategic"),
                composite_score=   meta_result.get("composite_score"),
                risk_score=        meta_result.get("risk_score"),
                fit_score=         meta_result.get("fit_score"),
                confidence=        meta_result.get("aggregate_confidence"),
                recommendation=    meta_result.get("final_recommendation"),
                final_explanation= meta_result.get("final_explanation"),
                red_flags=         meta_result.get("all_red_flags", []),
                weights=           weights,
                agent_outputs=     agent_results,
                vendor_identity=   collected.vendor,
                prompt_hash=       response_data["prompt_hash"],
                model_id=          response_data["model_id"],
            )
            EvaluationRepository(db).add(eval_row)  # stamps the org

            # Store in ChromaDB for RAG cross-vendor context
            store_evaluation(evaluation_id, response_data, org_id=org_id)

            # ── Mark job complete ─────────────────────────────────────────────
            await _update_job(job_id, db,
                              status="complete",
                              current_step="Done",
                              progress=100,
                              result=response_data)

            await db.commit()
            log.info("job.completed",
                     recommendation=meta_result.get("final_recommendation"),
                     composite_score=meta_result.get("composite_score"))

        except Exception as e:
            # Record failure — never silently lose work
            # The job shows a readable reason; the log keeps the exception
            error_msg = describe_failure(e)
            log.exception("job.failed", error=f"{type(e).__name__}: {e}")

            try:
                await _update_job(job_id, db,
                                  status="failed",
                                  current_step="Pipeline failed",
                                  error=error_msg)
                await db.commit()
            except Exception as inner_e:
                log.exception("job.failure_not_recorded", error=str(inner_e))


# ─── POST /evaluate — Returns 202 Immediately ────────────────────────────────

@router.post("/evaluate", dependencies=[require("can_run")])
async def evaluate_vendor(
    request:          EvaluateRequest,
    background_tasks: BackgroundTasks,
    org_id:           OrgId,
    principal:        CurrentPrincipal,
    db:               AsyncSession = Depends(get_db),
):
    """
    Submit a vendor evaluation request.

    RETURNS IMMEDIATELY with job_id (202 Accepted).
    The 2-minute pipeline runs in the background.
    Poll GET /jobs/{job_id} for status and result.

    WHY 202 AND NOT 200?
        HTTP 200 means "I finished the work."
        HTTP 202 means "I accepted your request and am working on it."
        The work is not done when this endpoint responds — hence 202.
        This is the correct semantics, not pedantry.
    """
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

    # Queue the pipeline as a background task
    # This returns immediately — the pipeline starts after the HTTP response is sent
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
            "message":       "Evaluation started. Poll /api/v1/jobs/{job_id} for progress.",
            "poll_url":      f"/api/v1/jobs/{job_id}",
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

    Poll this every 3 seconds from the frontend.
    When status == "complete", the full evaluation result is in response.result.
    When status == "failed", the error message is in response.error.

    Frontend polling pattern (JavaScript):
        const poll = async (jobId) => {
            while (true) {
                const res  = await fetch(`/api/v1/jobs/${jobId}`)
                const job  = await res.json()
                updateUI(job.current_step, job.progress)
                if (job.status === 'complete') { showResult(job.result); break }
                if (job.status === 'failed')   { showError(job.error);   break }
                await sleep(3000)  // wait 3 seconds, then poll again
            }
        }
    """
    job = await JobRepository(db).get(job_id)

    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    if job.status == "complete":
        return job.to_complete_dict()

    if job.status == "failed":
        return {
            **job.to_status_dict(),
            "error": job.error,
        }

    # pending or running — return status without result
    return job.to_status_dict()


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

    agent_outputs = row.agent_outputs or {}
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
    return get_collection_stats(org_id=org_id)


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
