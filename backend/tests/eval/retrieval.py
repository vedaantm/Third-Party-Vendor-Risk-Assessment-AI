"""
What retrieval returns for each agent call of a replay (ADR 0036).

A replay answers each agent's RAG context from the snapshot: the text the
agent saw when the case was recorded. That text does not say which chunks
it came from, or how near they were to the query. TracingSource replays as
usual and, for every rag_context call, also runs knowledge_base.retrieve,
the production retrieval, on an eval store: a throwaway in-memory store
(vector_store.MemoryCollection, exact cosine ranking, the production
embeddings) seeded with the production texts and holding no past
evaluations (evals run as their own organisation, which has none).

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

Nothing here is written to a database, and rag_service (the production
store) is never imported.
The local embedding model (MiniLM) is downloaded once on first use; after
that no network and no model key are needed.
"""

import asyncio
import contextlib
import threading
from collections import Counter
from collections.abc import Coroutine, Iterator
from typing import Any, TypeVar

from app.services import knowledge_base as kb
from app.services.companies.identity import VendorIdentity

T = TypeVar("T")


def blocking(coro: Coroutine[Any, Any, T]) -> T:
    """
    The coroutine's result, from sync code: retrieval is async (it runs
    on the database in production), and some eval entry points are not.
    Inside a running event loop it runs on a thread of its own.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    out: dict[str, Any] = {}

    def run() -> None:
        try:
            out["value"] = asyncio.run(coro)
        except BaseException as e:  # noqa: BLE001 (raised again below)
            out["error"] = e

    worker = threading.Thread(target=run)
    worker.start()
    worker.join()
    if "error" in out:
        raise out["error"]
    return out["value"]


@contextlib.contextmanager
def eval_store() -> Iterator[kb.Collections]:
    """A seeded store in this process, gone afterwards."""
    store = kb.memory_collections()
    blocking(kb.seed(store))
    yield store


async def trace(
    store: kb.Collections,
    recorded: str,
    vendor_name: str,
    industry: str | None,
    domain: str,
    org_id: str,
) -> dict:
    """One agent's retrieval, every chunk ranked, against what it was given."""
    got = await kb.retrieve(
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
            await trace(self.store, recorded, vendor_name, industry, domain, org_id)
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
