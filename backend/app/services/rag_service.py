# backend/app/services/rag_service.py

"""
RAG context for the agents, from three Chroma collections (ADR 0010):

    industry_benchmarks       shared: seeded text, public guidance only
    compliance_requirements   shared: seeded text, public guidance only
    vendor_evaluations        tenant-owned: every entry carries org_id, and
                              every read filters on it

The tenant collection is reached only through store_evaluation,
retrieve_context and get_collection_stats, and each of them requires an
org_id. A missing one raises MissingOrgError before any query runs; there
is no unfiltered fallback.
"""

import sys

import chromadb
from chromadb.utils.embedding_functions import ONNXMiniLM_L6_V2

from app.log import get_logger
from app.services import knowledge_base
from app.services.chroma_paths import REAL_CHROMA_DIR, guard_chroma_path
from app.settings import settings

__all__ = [
    "PAST_EVALUATIONS",
    "REAL_CHROMA_DIR",   # re-exported from chroma_paths
    "MissingOrgError",
    "get_collection_stats",
    "retrieve_context",
    "store_evaluation",
]

log = get_logger(__name__)

CHROMA_PATH = settings.chroma_path
PAST_EVALUATIONS = knowledge_base.PAST_EVALUATIONS
MissingOrgError = knowledge_base.MissingOrgError

# Old name, kept: tests import _guard_chroma_path (and REAL_CHROMA_DIR) from here
_guard_chroma_path = guard_chroma_path


_guard_chroma_path(CHROMA_PATH, under_pytest="pytest" in sys.modules)

_embedding_fn = ONNXMiniLM_L6_V2()
_client = chromadb.PersistentClient(path=CHROMA_PATH)

# ── Three separate collections ────────────────────────────
# 1. Industry benchmarks — pre-populated, used from day one (shared)
# 2. Compliance requirements — pre-populated per industry (shared)
# 3. Past evaluations — grows over time; one org's entries are only ever
#    returned to that org
# Module attributes, read at each call: tests point them at a store of their own

_benchmarks, _compliance_kb, _evaluations = knowledge_base.open_collections(
    _client, _embedding_fn
)


def _store() -> knowledge_base.Collections:
    return knowledge_base.Collections(_benchmarks, _compliance_kb, _evaluations)


# ── Pre-populate benchmarks on first run ──────────────────

def _seed_benchmarks():
    """
    Seeds ChromaDB with the industry benchmarks and compliance requirements
    (knowledge_base.BENCHMARK_DOCS, COMPLIANCE_DOCS). These give agents
    useful context from the very first evaluation.

    Upserts on every startup (ids are stable, so this is idempotent) — the
    old "skip if already seeded" check meant edits to these texts never
    reached an existing chroma_db volume.
    """
    log.info("rag.seeding")
    knowledge_base.seed(_store())
    log.info("rag.seeded", benchmarks=len(knowledge_base.BENCHMARK_DOCS),
             compliance_requirements=len(knowledge_base.COMPLIANCE_DOCS))


# Run seeding at import time
_seed_benchmarks()


# ── Tenant scoping ────────────────────────────────────────

_require_org = knowledge_base.require_org
_org_filter = knowledge_base.org_filter


# ── Public functions ──────────────────────────────────────

def retrieve_context(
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
    org = _require_org(org_id)   # before any query: never swallowed
    return knowledge_base.retrieve(_store(), vendor_name, industry, domain, org).context


def store_evaluation(evaluation_id: str, result: dict, *, org_id: str) -> None:
    """Saves a completed evaluation into ChromaDB, tagged with its org.
    Raises MissingOrgError without a valid org_id; nothing is written."""
    org = _require_org(org_id)
    vendor_name    = result.get("vendor_name", "unknown")
    recommendation = result.get("recommendation", "UNKNOWN")
    composite      = result.get("composite_score", 0)
    red_flags      = result.get("red_flags", [])

    document = f"""
Vendor: {vendor_name}
Recommendation: {recommendation}
Composite Score: {composite}/100
Risk Score: {result.get("risk_score", 0)}/100
Fit Score: {result.get("fit_score", 0)}/100
Confidence: {result.get("confidence", 0):.0%}
Agent Scores: Financial={result.get("agent_scores", {}).get("financial", "N/A")},
Compliance={result.get("agent_scores", {}).get("compliance", "N/A")},
Operational={result.get("agent_scores", {}).get("operational", "N/A")},
Reputation={result.get("agent_scores", {}).get("reputation", "N/A")},
Strategic={result.get("agent_scores", {}).get("strategic", "N/A")}
Red Flags: {", ".join(red_flags) if red_flags else "None"}
Summary: {result.get("final_explanation", "")[:400]}
""".strip()

    metadata = {
        "org_id":          org,
        "vendor_name":     vendor_name,
        "recommendation":  recommendation,
        "composite_score": float(composite),
        "risk_score":      float(result.get("risk_score", 0)),
        "fit_score":       float(result.get("fit_score", 0)),
        "red_flag_count":  len(red_flags),
    }

    try:
        _evaluations.upsert(
            ids=[evaluation_id],
            documents=[document],
            metadatas=[metadata],
        )
        log.info("rag.evaluation_stored", vendor=vendor_name)
    except Exception as e:
        log.warning("rag.store_failed", vendor=vendor_name, error=str(e))


def _count_for_org(org: str) -> int:
    return knowledge_base.count_for_org(_evaluations, org)


def get_collection_stats(*, org_id: str) -> dict:
    """Collection sizes; past evaluations are counted for the caller's org only."""
    org = _require_org(org_id)
    try:
        return {
            "vendor_evaluations":      _count_for_org(org),
            "industry_benchmarks":     _benchmarks.count(),
            "compliance_requirements": _compliance_kb.count(),
            "chroma_path":             CHROMA_PATH,
            "status":                  "ok",
        }
    except Exception as e:
        return {"status": "error", "error": str(e)}