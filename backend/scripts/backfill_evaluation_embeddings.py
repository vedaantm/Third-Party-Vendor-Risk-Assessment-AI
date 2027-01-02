# backend/scripts/backfill_evaluation_embeddings.py

"""
Give every saved evaluation its RAG entry (ADR 0050): the past
evaluations Chroma held, rebuilt from the evaluations table, which has
every one of them with its org. Only evaluations without an entry are
written, so it is quick once done, and safe to run again or from several
containers at once.

    python -m scripts.backfill_evaluation_embeddings     (the container, at start)

Runs as the app (DATABASE_URL), inside each org in turn, like a request:
row-level security holds every read and write to that org. The list of
orgs comes through the narrow SECURITY DEFINER function the nightly audit
check uses (migration 0008), and every evaluation is requested with an
audit event, so no org with evaluations is missed.
"""

import asyncio
import sys
from collections.abc import Callable
from typing import Any

from sqlalchemy import select

from app.db import tenant
from app.db.database import AsyncSessionLocal
from app.db.models import Evaluation, EvaluationEmbedding
from app.db.repositories import orgs_with_audit_events
from app.log import get_logger
from app.services import knowledge_base as kb

log = get_logger("scripts.backfill_evaluation_embeddings")

BATCH = 64


def as_result(e: Evaluation) -> dict:
    """The evaluation row as the response store_evaluation is given."""
    return {
        "vendor_name": e.vendor_name,
        "recommendation": e.recommendation or "UNKNOWN",
        "composite_score": e.composite_score or 0,
        "risk_score": e.risk_score or 0,
        "fit_score": e.fit_score or 0,
        "confidence": e.confidence or 0,
        "agent_scores": {
            "financial": e.financial_score,
            "compliance": e.compliance_score,
            "operational": e.operational_score,
            "reputation": e.reputation_score,
            "strategic": e.strategic_score,
        },
        "red_flags": e.red_flags or [],
        "final_explanation": e.final_explanation or "",
    }


async def backfill(sessions: Callable[[], Any] = AsyncSessionLocal) -> int:
    async with sessions() as db:
        orgs = await orgs_with_audit_events(db)
    store = kb.db_collections(sessions).evaluations
    written = 0
    for org in orgs:
        with tenant.tenant_scope(org):
            async with sessions() as db:
                # The org filter as well as row-level security: either alone
                # keeps another org's rows out
                have = set(
                    (
                        await db.execute(
                            select(EvaluationEmbedding.id).where(
                                EvaluationEmbedding.org_id == org
                            )
                        )
                    ).scalars()
                )
                found = await db.execute(
                    select(Evaluation).where(Evaluation.org_id == org)
                )
                rows = [e for e in found.scalars() if e.evaluation_id not in have]
            for start in range(0, len(rows), BATCH):
                batch = rows[start : start + BATCH]
                entries = [
                    kb.evaluation_entry(as_result(e), kb.require_org(org))
                    for e in batch
                ]
                await store.upsert(
                    ids=[e.evaluation_id for e in batch],
                    documents=[doc for doc, _ in entries],
                    metadatas=[meta for _, meta in entries],
                )
            written += len(rows)
    log.info("rag.backfilled", orgs=len(orgs), written=written)
    return written


def main() -> int:
    try:
        written = asyncio.run(backfill())
    except Exception as e:
        log.exception("rag.backfill_failed")
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"past evaluations: {written} added to the RAG store")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
