# backend/app/services/evaluation_jobs.py

"""
What an evaluation writes to the database, shared by the API and the
workflow worker (ADR 0049): the certification cache (Redis, then
Postgres), the job's row, and the finished Evaluation.

Every write is safe to repeat: a workflow step that is retried after a
crash (or a worker that dies after writing but before reporting) writes
the same thing again, never a second row.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import CertCache, Evaluation
from app.db.repositories import (
    CertCacheRepository,
    EvaluationRepository,
    JobRepository,
)
from app.log import get_logger
from app.services import blobs
from app.services.cache import (
    cert_cache_key,
    get_cert_cache_redis,
    set_cert_cache_redis,
)
from app.services.rag_service import store_evaluation
from app.settings import settings

log = get_logger(__name__)

FINAL_STATUSES = ("complete", "failed")


# ─── Cache Helpers (Three-Tier: Redis → Supabase → Pipeline) ─────────────────

CERT_CACHE_TTL_DAYS = 7


def parse_cert_cache_valid_after(raw: str | None) -> datetime | None:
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
CERT_CACHE_VALID_AFTER = parse_cert_cache_valid_after(settings.cert_cache_valid_after)


async def read_cert_cache(cache_key: str, db: AsyncSession) -> dict | None:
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
        return None  # Cache miss — must run pipeline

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
        "certifications_found": row.certifications_found or [],
        "certification_evidence_tiers": row.certification_evidence_tiers or {},
        "regulatory_frameworks_disclosed": row.regulatory_frameworks_disclosed or [],
        "evidence": row.evidence or [],
        "sources_checked": row.sources_checked or [],
        "edgar_cik": row.edgar_cik,
    }
    await set_cert_cache_redis(cache_key, cert_data)  # Warm Redis for next read
    return cert_data


async def write_cert_cache(cache_key: str, cert_result: dict, db: AsyncSession) -> None:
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
        row.certifications_found = cert_result.get("certifications_found", [])
        row.certification_evidence_tiers = cert_result.get(
            "certification_evidence_tiers", {}
        )
        row.regulatory_frameworks_disclosed = cert_result.get(
            "regulatory_frameworks_disclosed", []
        )
        row.evidence = cert_result.get("evidence", [])
        row.sources_checked = cert_result.get("sources_checked", [])
        row.edgar_cik = cert_result.get("edgar_cik")
        row.cached_at = datetime.now(UTC)
    else:
        cache.add(
            CertCache(
                vendor_name=key,
                certifications_found=cert_result.get("certifications_found", []),
                certification_evidence_tiers=cert_result.get(
                    "certification_evidence_tiers", {}
                ),
                regulatory_frameworks_disclosed=cert_result.get(
                    "regulatory_frameworks_disclosed", []
                ),
                evidence=cert_result.get("evidence", []),
                sources_checked=cert_result.get("sources_checked", []),
                edgar_cik=cert_result.get("edgar_cik"),
            )
        )

    await db.flush()
    log.info("cert_cache.written", cache_key=cache_key)


# ─── Job Status Helpers ───────────────────────────────────────────────────────


async def update_job(
    job_id: str,
    db: AsyncSession,
    status: str | None = None,
    current_step: str | None = None,
    progress: int | None = None,
    result_key: str | None = None,
    error: str | None = None,
) -> None:
    """
    Update a job's status in PostgreSQL.
    Called at each meaningful step of the pipeline so the frontend
    always has current state to display.

    Example calls throughout the pipeline:
        await update_job(job_id, db, current_step="Scraping financial data", progress=5)
        await update_job(job_id, db, current_step="Running compliance agent", progress=52)
        await update_job(job_id, db, status="complete", progress=100, result_key=key)
    """
    updates: dict[str, Any] = {"updated_at": datetime.now(UTC)}
    if status is not None:
        updates["status"] = status
    if current_step is not None:
        updates["current_step"] = current_step
    if progress is not None:
        updates["progress"] = progress
    if result_key is not None:
        updates["result_key"] = result_key
    if error is not None:
        updates["error"] = error

    await JobRepository(db).update(job_id, **updates)
    await db.commit()


async def persist(
    db: AsyncSession,
    *,
    job_id: str,
    evaluation_id: str,
    run_by: str | None,
    vendor_name: str,
    client_profile: dict,
    weights: dict,
    vendor_identity: dict,
    agent_results: dict[str, Any],
    meta: dict,
    response: dict,
    org_id: str,
) -> None:
    """
    The Evaluation row, its RAG copy and the job marked complete. Run
    again for the same evaluation (a retried step), the row already there
    is kept and nothing is added twice.
    """

    def safe_score(agent_name: str) -> float | None:
        r = agent_results.get(agent_name)
        return r.get("score") if r else None

    # The large parts go to object storage first (ADR 0051): a retried
    # step writes the same keys again, and no row names a missing blob
    outputs_key = await blobs.save(
        blobs.agent_outputs_key(org_id, evaluation_id), agent_results
    )
    result_key = await blobs.save(blobs.job_result_key(org_id, job_id), response)

    evaluations = EvaluationRepository(db)
    if await evaluations.get(evaluation_id) is None:
        evaluations.add(  # stamps the org
            Evaluation(
                evaluation_id=evaluation_id,
                run_by=run_by,
                vendor_name=vendor_name,
                company_name=client_profile["company_name"],
                financial_score=safe_score("financial"),
                compliance_score=safe_score("compliance"),
                operational_score=safe_score("operational"),
                reputation_score=safe_score("reputation"),
                strategic_score=safe_score("strategic"),
                composite_score=meta.get("composite_score"),
                risk_score=meta.get("risk_score"),
                fit_score=meta.get("fit_score"),
                confidence=meta.get("aggregate_confidence"),
                recommendation=meta.get("final_recommendation"),
                final_explanation=meta.get("final_explanation"),
                red_flags=meta.get("all_red_flags", []),
                weights=weights,
                agent_outputs_key=outputs_key,
                vendor_identity=vendor_identity,
                prompt_hash=response["prompt_hash"],
                model_id=response["model_id"],
            )
        )
    else:
        log.info("evaluation.already_saved", evaluation_id=evaluation_id)

    # Saved as RAG context for the org's later evaluations (an upsert by id)
    await store_evaluation(evaluation_id, response, org_id=org_id)

    await update_job(
        job_id,
        db,
        status="complete",
        current_step="Done",
        progress=100,
        result_key=result_key,
    )
    await db.commit()
    log.info(
        "job.completed",
        recommendation=meta.get("final_recommendation"),
        composite_score=meta.get("composite_score"),
    )


async def fail(db: AsyncSession, job_id: str, error: str) -> None:
    """The job marked failed with a readable reason, unless it already finished."""
    job = await JobRepository(db).get(job_id)
    if job is not None and job.status == "complete":
        log.warning("job.failure_after_completion", error=error)
        return
    await update_job(
        job_id, db, status="failed", current_step="Pipeline failed", error=error
    )
    await db.commit()
