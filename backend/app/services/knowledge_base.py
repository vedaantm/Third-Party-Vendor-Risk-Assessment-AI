# backend/app/services/knowledge_base.py

"""
The RAG knowledge base itself: the seed texts, and retrieval over a set of
collections (ADR 0010, ADR 0036; since ADR 0050 in Postgres with pgvector,
app/services/vector_store.py). Importing this module opens and writes
nothing.

rag_service opens the production store and answers the agents through
retrieve(); the eval harness opens a throwaway store of its own
(vector_store.MemoryCollection) with the same texts and the same
retrieve(), so what it measures is what production retrieves. retrieve() returns the context block the agent's prompt gets and
a trace of every query behind it: the collection, the query text, the chunk
ids ranked with their distances, and which of them reached the prompt.
"""

import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, NamedTuple

from app.log import get_logger
from app.services.vector_store import Collection, MemoryCollection

log = get_logger(__name__)

BENCHMARKS = "industry_benchmarks"
COMPLIANCE = "compliance_requirements"
PAST_EVALUATIONS = "vendor_evaluations"

PAST_EVAL_LIMIT = 2
PAST_EVAL_FETCH = 10

# Distances differ in the last float digits between CPUs; a trace keeps
# the digits that mean something, so two runs on one machine compare equal
DISTANCE_DIGITS = 4

# The compliance requirements reach these agents only
COMPLIANCE_DOMAINS = ("compliance", "financial", "strategic")

# These texts must stay consistent with INDUSTRY_CERT_MAP and the compliance
# agent prompt: regulations (GDPR, CCPA, HIPAA, SOX) are never described as
# certifications, and no text gives platform scores for named vendors (that
# anchors the agents on a remembered number).
BENCHMARK_DOCS: list[dict[str, Any]] = [
    {
        "id": "bench_it_services",
        "text": """IT Services & Software industry benchmarks:
Financial: Typical current ratio 1.8-2.5.
Debt-to-equity ratio acceptable up to 1.5. Net margin healthy above 12%.
Revenue growth healthy above 8% YoY. EBITDA margin typically 18-25%.
Interest coverage ratio should exceed 5x for investment grade.
Red flags: D/E above 3, negative EBITDA, revenue decline two consecutive years.""",
        "metadata": {"industry": "IT Services", "type": "financial_benchmark"},
    },
    {
        "id": "bench_manufacturing",
        "text": """Manufacturing industry benchmarks:
Financial: Current ratio 1.4-2.0.
Debt-to-equity acceptable up to 2.0 due to capital intensity.
Net margin healthy above 7%. Revenue growth healthy above 5% YoY.
Gross margin typically 25-40%. Interest coverage should exceed 3x.
Red flags: D/E above 4, current ratio below 1.0, negative gross margin.
Supply chain risk elevated — operational resilience critical.""",
        "metadata": {"industry": "Manufacturing", "type": "financial_benchmark"},
    },
    {
        "id": "bench_financial_services",
        "text": """Financial Services industry benchmarks:
Higher regulatory scrutiny than most sectors.
Required certifications: SOC1 and SOC2 Type II. ISO27001 strongly preferred.
PCI-DSS required for any payment processing vendor.
Revenue concentration above 30% in one client is high risk.
Red flags: Any SEC/FINRA action, missing SOC2 Type II, credit rating below BBB.""",
        "metadata": {"industry": "Financial Services", "type": "financial_benchmark"},
    },
    {
        "id": "bench_healthcare",
        "text": """Healthcare industry benchmarks:
HIPAA is a regulation, not a certification — there is no official HIPAA
certification, so its absence from certifications_found is expected.
Vendors handling PHI must comply with HIPAA and sign a Business Associate
Agreement (BAA) before contract.
FDA 21 CFR Part 11 applies to software that manages regulated electronic records.
Required certification: SOC2 Type II. ISO27001 strongly preferred.
Operational resilience is critical given patient safety implications.
Red flags: Any FDA warning letter, HIPAA violation history.""",
        "metadata": {"industry": "Healthcare", "type": "financial_benchmark"},
    },
    {
        "id": "bench_logistics",
        "text": """Logistics & Supply Chain industry benchmarks:
Financial: Capital intensive sector.
On-time delivery rate should exceed 95% for top-tier vendors.
ISO 9001 and ISO 14001 commonly held. ISO 45001 for safety-critical.
Operational resilience critical — BCP and disaster recovery required.
Geographic coverage and last-mile capability are key differentiators.
Red flags: Delivery rate below 90%, no BCP documentation, key-person dependency.""",
        "metadata": {"industry": "Logistics", "type": "financial_benchmark"},
    },
]

COMPLIANCE_DOCS: list[dict[str, Any]] = [
    {
        "id": "comp_universal",
        "text": """Universal compliance requirements (all industries):
OFAC sanctions check is mandatory — any confirmed match = immediate reject.
Required certifications depend on the vendor's industry; there is no single
certification required of every vendor.
GDPR and CCPA are regulations, not certifications: vendors handling personal
data must comply with them, and they are never "missing certifications".
Anti-bribery policy (FCPA compliance) required for international vendors.
UBO declaration required under FinCEN Beneficial Ownership Rule.
Business registration verified via state Secretary of State database.
Credit rating below BB- is a financial red flag across all sectors.""",
        "metadata": {"industry": "all", "type": "compliance_requirement"},
    },
    {
        "id": "comp_it_services",
        "text": """IT Services compliance requirements:
SOC2 Type II: mandatory. Issued by registered CPA firm (verify via PCAOB).
ISO/IEC 27001: strongly preferred, often contractually required (not mandatory).
ISO 27701: preferred if vendor processes personal data at scale.
CSA STAR: cloud-specific certification, important for SaaS vendors.
Penetration testing reports: request last 12-month report.
Data processing agreement (DPA) must be signed before contract.
Incident response plan: required, test annually.""",
        "metadata": {"industry": "IT Services", "type": "compliance_requirement"},
    },
    {
        "id": "comp_manufacturing",
        "text": """Manufacturing compliance requirements:
ISO 9001: quality management, widely held in sector.
ISO 14001: environmental management, increasingly required.
ISO 45001: occupational health and safety.
Export control: ITAR/EAR compliance if defense-related components.
Modern slavery statement required if vendor has UK/California operations.
Product liability insurance minimum $5M recommended.
Supply chain audit rights clause in contract recommended.""",
        "metadata": {"industry": "Manufacturing", "type": "compliance_requirement"},
    },
]


# ─── Collections ──────────────────────────────────────────────────────────────


class Collections(NamedTuple):
    benchmarks: Collection  # shared, seeded text
    compliance: Collection  # shared, seeded text
    evaluations: Collection  # tenant-owned, every entry has org_id


def memory_collections() -> Collections:
    """A throwaway store in this process (the eval harness, tests)."""
    return Collections(
        MemoryCollection(BENCHMARKS),
        MemoryCollection(COMPLIANCE),
        MemoryCollection(PAST_EVALUATIONS),
    )


def db_collections(sessions: Any) -> Collections:
    """The store in the database sessions opens (production: the app's)."""
    from app.db.vectors import DbCollection

    return Collections(
        DbCollection(BENCHMARKS, sessions),
        DbCollection(COMPLIANCE, sessions),
        DbCollection(PAST_EVALUATIONS, sessions, tenant_owned=True),
    )


async def seed(store: Collections) -> None:
    """Upsert the seed texts; ids are stable, so this is idempotent."""
    await store.benchmarks.upsert(
        ids=[d["id"] for d in BENCHMARK_DOCS],
        documents=[d["text"] for d in BENCHMARK_DOCS],
        metadatas=[d["metadata"] for d in BENCHMARK_DOCS],
    )
    await store.compliance.upsert(
        ids=[d["id"] for d in COMPLIANCE_DOCS],
        documents=[d["text"] for d in COMPLIANCE_DOCS],
        metadatas=[d["metadata"] for d in COMPLIANCE_DOCS],
    )


# ─── Tenant scoping ───────────────────────────────────────────────────────────


class MissingOrgError(ValueError):
    """A past-evaluations read or write without a valid org_id."""


def require_org(org_id: str | None) -> str:
    """The org as a canonical uuid string, or MissingOrgError."""
    if not isinstance(org_id, str) or not org_id:
        raise MissingOrgError("past evaluations need the caller's org_id")
    try:
        return str(uuid.UUID(org_id))
    except ValueError:
        raise MissingOrgError("org_id is not a uuid") from None


def org_filter(org: str) -> dict:
    return {"org_id": org}


async def count_for_org(evaluations: Collection, org: str) -> int:
    return await evaluations.count(where=org_filter(org))


def evaluation_entry(result: dict, org: str) -> tuple[str, dict]:
    """
    The document and metadata a completed evaluation is stored as, in the
    past-evaluations collection. org must come from require_org.
    """
    vendor_name = result.get("vendor_name", "unknown")
    recommendation = result.get("recommendation", "UNKNOWN")
    composite = result.get("composite_score", 0)
    red_flags = result.get("red_flags", [])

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
        "org_id": org,
        "vendor_name": vendor_name,
        "recommendation": recommendation,
        "composite_score": float(composite),
        "risk_score": float(result.get("risk_score", 0)),
        "fit_score": float(result.get("fit_score", 0)),
        "red_flag_count": len(red_flags),
    }
    return document, metadata


# ─── Retrieval ────────────────────────────────────────────────────────────────


@dataclass
class Hit:
    id: str
    distance: float | None


@dataclass
class Query:
    """One query against one collection, and what came of it."""

    collection: str
    text: str
    n_results: int
    where: dict | None = None
    hits: list[Hit] = field(default_factory=list)  # ranked, nearest first
    used: list[str] = field(default_factory=list)  # ids whose text reached the prompt
    note: str = ""  # why nothing was asked, or what was dropped
    error: str = ""  # the query failed; the prompt went without this part


@dataclass
class Retrieval:
    context: str  # the block the agent's prompt gets ("" for none)
    queries: list[Query]

    def as_dict(self) -> dict:
        return asdict(self)


async def _ask(collection: Collection, query: Query) -> tuple[list, list]:
    """Run query on collection; fills its hits. Returns (documents, metadatas)."""
    found = await collection.query(query.text, query.n_results, query.where)
    query.hits = [Hit(m.id, round(m.distance, DISTANCE_DIGITS)) for m in found]
    return [m.document for m in found], [m.metadata for m in found]


async def _top(
    store_part: Collection, query: Query, header: str, parts: list[str], top_k: int = 1
) -> None:
    """The top_k nearest chunks of a shared collection, under header, nearest first."""
    try:
        docs, _ = await _ask(store_part, query)
        if docs:
            query.used = [h.id for h in query.hits[:top_k]]
            parts.append(header + "\n" + "\n\n".join(docs[:top_k]))
    # Any failure (the database, the model): the prompt goes without this
    # part, and the evaluation goes on, as it always has
    except Exception as e:  # noqa: BLE001
        query.error = str(e)
        log.warning("rag.retrieval_failed", collection=query.collection, error=str(e))


async def retrieve(
    store: Collections,
    vendor_name: str,
    industry: str | None,
    domain: str,
    org: str,
    *,
    rank: int | None = 1,
    top_k: int = 1,
) -> Retrieval:
    """
    The RAG context for one agent, and how it was found. Combines:
    - the nearest industry benchmark (shared)
    - the nearest compliance requirements, for COMPLIANCE_DOMAINS (shared)
    - up to PAST_EVAL_LIMIT past evaluations of other vendors, from org only

    org must come from require_org. top_k is how many chunks of each shared
    collection reach the prompt, nearest first: production uses 1, and the
    RAG ablation (ADR 0041) compares 3 and 5. rank is how many the trace
    ranks (None: all of them; never fewer than top_k); the context does not
    depend on it.
    """
    if top_k < 1:
        raise ValueError(f"top_k is at least 1, not {top_k}")
    parts: list[str] = []
    queries: list[Query] = []

    async def size(collection: Collection) -> int:
        if rank is not None:
            return max(rank, top_k)
        return max(1, await collection.count())

    # 1. Industry benchmarks
    q = Query(
        BENCHMARKS,
        f"{industry} {domain} financial benchmarks scores averages",
        await size(store.benchmarks),
        {"type": "financial_benchmark"},
    )
    queries.append(q)
    await _top(store.benchmarks, q, f"INDUSTRY BENCHMARKS ({industry}):", parts, top_k)

    # 2. Compliance requirements
    if domain in COMPLIANCE_DOMAINS:
        q = Query(
            COMPLIANCE,
            f"{industry} compliance requirements certifications",
            await size(store.compliance),
        )
        queries.append(q)
        await _top(
            store.compliance, q, f"COMPLIANCE REQUIREMENTS ({industry}):", parts, top_k
        )

    # 3. Past evaluations of OTHER vendors, from this org only. The query is
    #    industry/domain only, and the vendor's own evaluations are dropped,
    #    so a run never anchors on the vendor's last score.
    try:
        org_evals = await count_for_org(store.evaluations, org)
    except Exception as e:  # noqa: BLE001 (as in _top)
        log.warning("rag.retrieval_failed", collection=PAST_EVALUATIONS, error=str(e))
        org_evals, count_error = 0, str(e)
    else:
        count_error = ""
    q = Query(
        PAST_EVALUATIONS,
        f"{industry} {domain} risk evaluation",
        # Over-fetch so PAST_EVAL_LIMIT remain after dropping same-vendor rows
        min(PAST_EVAL_FETCH, org_evals),
        org_filter(org),
    )
    queries.append(q)
    if count_error:
        q.error = count_error
    elif org_evals == 0:
        q.note = "this org has no past evaluations"
    else:
        try:
            docs, metas = await _ask(store.evaluations, q)
            key = vendor_name.lower().strip()
            kept = [
                (hit.id, meta or {})
                for hit, _doc, meta in zip(q.hits, docs, metas)
                if str((meta or {}).get("vendor_name", "")).lower().strip() != key
            ]
            dropped = len(q.hits) - len(kept)
            if dropped:
                q.note = f"dropped {dropped} evaluation(s) of this vendor"
            kept = kept[:PAST_EVAL_LIMIT]
            if kept:
                q.used = [i for i, _ in kept]
                past_lines = ["PAST EVALUATIONS (benchmarks):"]
                for _, meta in kept:
                    past_lines.append(
                        f"- {meta.get('vendor_name', '?')}: "
                        f"{meta.get('recommendation', '?')} | "
                        f"Score: {meta.get('composite_score', 0):.0f}/100"
                    )
                parts.append("\n".join(past_lines))
        except Exception as e:  # noqa: BLE001 (as in _top)
            q.error = str(e)
            log.warning("rag.retrieval_failed", collection=q.collection, error=str(e))

    if not parts:
        return Retrieval("", queries)
    context = (
        "\n\n" + "=" * 50 + "\n"
        "KNOWLEDGE BASE CONTEXT (use as benchmarks):\n"
        + "=" * 50
        + "\n"
        + "\n\n".join(parts)
        + "\n"
        + "=" * 50
    )
    return Retrieval(context, queries)
