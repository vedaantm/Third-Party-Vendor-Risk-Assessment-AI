"""
What retrieval returns for each agent call of a replay (ADR 0036).

A replay answers each agent's RAG context from the snapshot: the text the
agent saw when the case was recorded. That text does not say which chunks
it came from, or how near they were to the query. TracingSource replays as
usual and, for every rag_context call, also runs knowledge_base.retrieve,
the production retrieval, on an eval store: a throwaway Chroma folder
seeded with the production texts and holding no past evaluations (evals
run as their own organisation, which has none).

Each trace holds, for one agent of one case:

    agent        the domain asked for (financial, compliance, ...)
    industry     the industry in the query
    context      the block that reached the prompt (the snapshot's)
    queries      every query behind it: collection, query text, filter,
                 every chunk of the collection ranked with its distance,
                 the ids whose text reached the prompt, and any note/error
    reproduced   retrieval today gives exactly the recorded block. When it
                 does not, the knowledge base or the retrieval changed after
                 the case was recorded: the ranking then describes today's
                 retrieval, and retrieved_context holds today's block.

Nothing here is written to a database or to backend/chroma_db, and
rag_service (which opens and seeds the production store) is never imported.
The local embedding model (MiniLM) is downloaded once on first use; after
that no network and no model key are needed.
"""

import contextlib
import tempfile
from collections import Counter
from collections.abc import Iterator
from typing import Any

from app.services import knowledge_base as kb
from app.services.companies.identity import VendorIdentity


@contextlib.contextmanager
def eval_store() -> Iterator[kb.Collections]:
    """A seeded store in a temporary folder, deleted afterwards."""
    import chromadb
    from chromadb.config import Settings
    from chromadb.utils.embedding_functions import ONNXMiniLM_L6_V2

    with tempfile.TemporaryDirectory(prefix="vendoriq-eval-chroma-") as folder:
        client = chromadb.PersistentClient(
            path=folder, settings=Settings(anonymized_telemetry=False)
        )
        store = kb.open_collections(client, ONNXMiniLM_L6_V2())
        kb.seed(store)
        yield store


def trace(
    store: kb.Collections,
    recorded: str,
    vendor_name: str,
    industry: str | None,
    domain: str,
    org_id: str,
) -> dict:
    """One agent's retrieval, every chunk ranked, against what it was given."""
    got = kb.retrieve(
        store, vendor_name, industry, domain, kb.require_org(org_id), rank=None
    )
    out: dict[str, Any] = {
        "agent": domain,
        "industry": industry,
        "reproduced": got.context == recorded,
        "context": recorded,
        "queries": got.as_dict()["queries"],
    }
    if not out["reproduced"]:
        out["retrieved_context"] = got.context
    return out


class TracingSource:
    """Answers as inner does, and traces every rag_context call."""

    def __init__(self, inner: Any, store: kb.Collections):
        self.inner = inner
        self.store = store
        self.traces: list[dict] = []

    async def financials(self, vendor: VendorIdentity) -> dict:
        return await self.inner.financials(vendor)

    async def compliance(self, vendor_name: str, industry: str | None) -> dict:
        return await self.inner.compliance(vendor_name, industry)

    async def certifications(self, vendor: VendorIdentity, step: Any) -> dict:
        return await self.inner.certifications(vendor, step)

    async def rag_context(
        self, vendor_name: str, industry: str | None, domain: str, org_id: str
    ) -> str:
        recorded = await self.inner.rag_context(vendor_name, industry, domain, org_id)
        self.traces.append(
            trace(self.store, recorded, vendor_name, industry, domain, org_id)
        )
        return recorded


def summary(by_case: dict[str, list[dict]]) -> dict:
    """Counts over every trace: what a reader checks first."""
    calls = [(case, t) for case, traces in sorted(by_case.items()) for t in traces]
    nearest: dict[str, dict[str, Counter]] = {}
    for _, t in calls:
        for q in t["queries"]:
            for chunk in q["used"]:
                agent = nearest.setdefault(t["agent"], {})
                agent.setdefault(q["collection"], Counter())[chunk] += 1
    return {
        "cases": len(by_case),
        "calls": len(calls),
        "reproduced": sum(t["reproduced"] for _, t in calls),
        "not_reproduced": [
            f"{c} {t['agent']}" for c, t in calls if not t["reproduced"]
        ],
        "errors": [
            f"{c} {t['agent']} {q['collection']}: {q['error']}"
            for c, t in calls
            for q in t["queries"]
            if q["error"]
        ],
        # agent -> collection -> chunk id -> how many calls put it in the prompt
        "chunks_used": {
            agent: {
                coll: dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
                for coll, counts in sorted(by_coll.items())
            }
            for agent, by_coll in sorted(nearest.items())
        },
    }
