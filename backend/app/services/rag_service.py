# backend/app/services/rag_service.py

"""
RAG context for the agents, from three collections in the app's database
(ADR 0010; pgvector since ADR 0050):

    industry_benchmarks       shared: seeded text, public guidance only
    compliance_requirements   shared: seeded text, public guidance only
    vendor_evaluations        tenant-owned: every entry carries org_id, every
                              read filters on it, and row-level security
                              holds it to the org on Postgres

Every API process and worker reads the same store, so an evaluation saved
by one is context for the next, wherever it runs.

The tenant collection is reached only through store_evaluation,
retrieve_context and get_collection_stats, and each of them requires an
org_id. A missing one raises MissingOrgError before any query runs; there
is no unfiltered fallback.

The shared texts are written by scripts/seed_knowledge.py (as the
database owner, when the container starts); importing this module opens
and writes nothing.
"""

from app.db.database import AsyncSessionLocal
from app.log import get_logger
from app.services import knowledge_base

__all__ = [
    "PAST_EVALUATIONS",
    "MissingOrgError",
    "get_collection_stats",
    "retrieve_context",
    "store_evaluation",
]

log = get_logger(__name__)

PAST_EVALUATIONS = knowledge_base.PAST_EVALUATIONS
MissingOrgError = knowledge_base.MissingOrgError

_require_org = knowledge_base.require_org


def _store() -> knowledge_base.Collections:
    # Read at each call: tests point AsyncSessionLocal at a database of their own
    return knowledge_base.db_collections(AsyncSessionLocal)


async def retrieve_context(
    vendor_name: str,
    industry: str | None,
    domain: str,
    *,
    org_id: str,
) -> str:
    """
    Retrieves relevant context for a specific agent domain
    (knowledge_base.retrieve): industry benchmarks and compliance
    requirements (shared), and past evaluations of other vendors of the
    same org.

    Returns a formatted string injected into the agent's prompt. Raises
    MissingOrgError without a valid org_id, before anything is queried.
    """
    org = _require_org(org_id)  # before any query: never swallowed
    found = await knowledge_base.retrieve(_store(), vendor_name, industry, domain, org)
    return found.context


async def store_evaluation(evaluation_id: str, result: dict, *, org_id: str) -> None:
    """Saves a completed evaluation as RAG context, tagged with its org.
    Raises MissingOrgError without a valid org_id; nothing is written.
    Any other failure is logged: the evaluation itself is already saved."""
    org = _require_org(org_id)
    vendor_name = result.get("vendor_name", "unknown")
    document, metadata = knowledge_base.evaluation_entry(result, org)
    try:
        await _store().evaluations.upsert(
            ids=[evaluation_id], documents=[document], metadatas=[metadata]
        )
        log.info("rag.evaluation_stored", vendor=vendor_name)
    except Exception as e:
        log.warning("rag.store_failed", vendor=vendor_name, error=str(e))


async def get_collection_stats(*, org_id: str) -> dict:
    """Collection sizes; past evaluations are counted for the caller's org only."""
    org = _require_org(org_id)
    store = _store()
    try:
        return {
            "vendor_evaluations": await knowledge_base.count_for_org(
                store.evaluations, org
            ),
            "industry_benchmarks": await store.benchmarks.count(),
            "compliance_requirements": await store.compliance.count(),
            "store": "postgres",
            "status": "ok",
        }
    except Exception as e:
        return {"status": "error", "error": str(e)}
