"""
RAG data split by tenant (Phase 1 items 6 and 7, ADR 0010; in Postgres
with pgvector since ADR 0050).

  - past evaluations carry org_id, and every read filters on it; a read or
    write without an org raises instead of falling back to unfiltered;
  - industry_benchmarks and compliance_requirements stay shared;
  - the backfill gives saved evaluations their entries, each in its own org;
  - the shared stores (both shared collections, cert_cache in SQL and Redis)
    never receive tenant-only data.

Each test gets its own temporary database (conftest.use_rag_store).
"""

import asyncio
import json

import fakeredis
import pytest
from auth_tokens import ORG, OTHER_ORG, bearer
from conftest import make_sessionmaker, use_rag_store
from sqlalchemy import select

from app.db.models import EvaluationEmbedding, KnowledgeChunk
from app.db.vectors import DbCollection
from app.services import cache, rag_service
from app.services.companies import identity
from app.services.rag_service import MissingOrgError


@pytest.fixture
def Session(db_url):
    engine, Session = asyncio.run(make_sessionmaker(db_url))
    yield Session
    asyncio.run(engine.dispose())


@pytest.fixture
def store(Session, monkeypatch):
    """rag_service on a fresh, seeded database of its own."""
    return use_rag_store(monkeypatch, Session)


def result(vendor, score=70.0, **extra):
    return {
        "vendor_name": vendor,
        "recommendation": "REVIEW",
        "composite_score": score,
        "risk_score": 60.0,
        "fit_score": 65.0,
        "confidence": 0.8,
        "agent_scores": {"financial": score},
        "red_flags": [],
        "final_explanation": f"{vendor} summary",
        **extra,
    }


def save(eval_id, res, org_id):
    asyncio.run(rag_service.store_evaluation(eval_id, res, org_id=org_id))


def context(org_id, vendor="Okta", industry="IT Services", domain="financial"):
    return asyncio.run(
        rag_service.retrieve_context(
            vendor_name=vendor, industry=industry, domain=domain, org_id=org_id
        )
    )


def rows(Session, model):
    async def go():
        async with Session() as s:
            return (await s.execute(select(model).order_by(model.id))).scalars().all()

    return asyncio.run(go())


# ── Item 6: past evaluations are per org ──────────────────


def test_one_orgs_evaluation_is_never_retrieved_for_another(store):
    save("eval-a", result("Initech Cloud"), ORG)
    ours = context(ORG)
    theirs = context(OTHER_ORG)
    assert "Initech Cloud" in ours and "PAST EVALUATIONS" in ours
    assert "Initech Cloud" not in theirs and "PAST EVALUATIONS" not in theirs


def test_an_org_gets_its_own_evaluations_even_when_others_have_more(store):
    # Without the filter, OTHER_ORG's 12 nearer entries would fill the top 10
    for i in range(12):
        save(f"eval-b{i}", result(f"Globex Vendor {i}"), OTHER_ORG)
    save("eval-a", result("Initech Cloud"), ORG)
    ours = context(ORG)
    assert "Initech Cloud" in ours and "Globex Vendor" not in ours
    assert "Initech Cloud" not in context(OTHER_ORG)


def test_every_stored_entry_carries_its_org(store, Session):
    save("eval-a", result("A"), ORG)
    save("eval-b", result("B"), OTHER_ORG.upper())
    got = {
        r.id: (r.org_id, r.meta["org_id"]) for r in rows(Session, EvaluationEmbedding)
    }
    # canonical spelling, in the column and the metadata alike
    assert got == {"eval-a": (ORG, ORG), "eval-b": (OTHER_ORG, OTHER_ORG)}


def test_saving_again_updates_the_one_entry(store, Session):
    save("eval-a", result("A", score=40.0), ORG)
    save("eval-a", result("A", score=90.0), ORG)
    [entry] = rows(Session, EvaluationEmbedding)
    assert entry.meta["composite_score"] == 90.0 and "90" in entry.document


@pytest.mark.parametrize("org_id", [None, "", "not-a-uuid", 123])
def test_retrieval_without_a_valid_org_raises_and_queries_nothing(
    store, monkeypatch, org_id
):
    save("eval-a", result("Initech Cloud"), ORG)

    async def no_query(*a, **kw):
        raise AssertionError("queried without an org")

    monkeypatch.setattr(DbCollection, "query", no_query)
    monkeypatch.setattr(DbCollection, "count", no_query)
    with pytest.raises(MissingOrgError):
        context(org_id)


def test_a_past_evaluations_read_without_an_org_filter_is_refused(store):
    with pytest.raises(ValueError, match="one org_id"):
        asyncio.run(store.evaluations.query("anything", 5))


def test_retrieval_requires_the_org_argument(store):
    with pytest.raises(TypeError):
        asyncio.run(
            rag_service.retrieve_context(
                vendor_name="Okta",
                industry="IT Services",  # type: ignore[call-arg]
                domain="financial",
            )
        )


@pytest.mark.parametrize("org_id", [None, "", "not-a-uuid"])
def test_storing_without_a_valid_org_raises_and_writes_nothing(store, Session, org_id):
    with pytest.raises(MissingOrgError):
        save("eval-x", result("X"), org_id)
    assert rows(Session, EvaluationEmbedding) == []


def test_shared_benchmarks_are_returned_for_both_orgs(store):
    for org in (ORG, OTHER_ORG):
        text = context(org, domain="compliance")
        assert "INDUSTRY BENCHMARKS (IT Services)" in text
        assert "COMPLIANCE REQUIREMENTS (IT Services)" in text
    assert context(ORG, domain="compliance") == context(OTHER_ORG, domain="compliance")


def test_a_database_failure_costs_the_context_not_the_evaluation(store, monkeypatch):
    async def down(*a, **kw):
        raise OSError("database unreachable")

    monkeypatch.setattr(DbCollection, "query", down)
    monkeypatch.setattr(DbCollection, "count", down)
    assert context(ORG) == ""
    save("eval-a", result("A"), ORG)  # logged, not raised


def test_stats_count_only_the_callers_evaluations(store):
    save("eval-a", result("A"), ORG)
    for i in range(3):
        save(f"eval-b{i}", result(f"B{i}"), OTHER_ORG)

    def stats(org):
        return asyncio.run(rag_service.get_collection_stats(org_id=org))

    assert stats(ORG)["vendor_evaluations"] == 1
    assert stats(OTHER_ORG)["vendor_evaluations"] == 3
    with pytest.raises(MissingOrgError):
        stats(None)


def test_rag_stats_endpoint_is_per_org(store):
    import httpx

    import main_api

    save("eval-b", result("B"), OTHER_ORG)

    async def get(org):
        transport = httpx.ASGITransport(app=main_api.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            return (await c.get("/api/v1/rag/stats", headers=bearer(org_id=org))).json()

    assert asyncio.run(get(ORG))["vendor_evaluations"] == 0
    assert asyncio.run(get(OTHER_ORG))["vendor_evaluations"] == 1


# ── The backfill from the evaluations table (ADR 0050) ────


def test_the_backfill_gives_each_saved_evaluation_its_entry_once(store, Session):
    from app.db.models import AuditEvent, Evaluation
    from scripts import backfill_evaluation_embeddings as backfill

    async def setup():
        async with Session() as s:
            for org, eid, vendor in (
                (ORG, "eval-1", "Initech"),
                (ORG, "eval-2", "Hooli"),
                (OTHER_ORG, "eval-3", "Globex"),
            ):
                s.add(
                    Evaluation(
                        org_id=org,
                        evaluation_id=eid,
                        vendor_name=vendor,
                        company_name="Acme",
                        composite_score=70.0,
                        recommendation="REVIEW",
                        red_flags=["late filings"],
                        final_explanation=f"{vendor} explained",
                    )
                )
                s.add(
                    AuditEvent(
                        org_id=org,
                        seq=1 if eid != "eval-2" else 2,
                        actor="x",
                        action="evaluation.requested",
                        target_type="job",
                        details={},
                        prev_hash="0" * 64,
                        hash=eid.ljust(64, "0"),
                    )
                )
            await s.commit()

    asyncio.run(setup())
    save("eval-1", result("Initech"), ORG)  # already has its entry
    assert asyncio.run(backfill.backfill(Session)) == 2
    got = {r.id: r.org_id for r in rows(Session, EvaluationEmbedding)}
    assert got == {"eval-1": ORG, "eval-2": ORG, "eval-3": OTHER_ORG}
    assert "- Globex: REVIEW | Score: 70/100" in context(OTHER_ORG, vendor="Other")
    assert asyncio.run(backfill.backfill(Session)) == 0  # nothing left to do


def test_the_seed_script_removes_texts_the_code_no_longer_has(Session):
    from app.services import knowledge_base as kb
    from scripts import seed_knowledge

    async def go():
        await kb.db_collections(Session).benchmarks.upsert(
            ids=["bench_retired"], documents=["old text"], metadatas=[{"type": "x"}]
        )
        return await seed_knowledge.seed(Session)

    assert asyncio.run(go()) == len(kb.BENCHMARK_DOCS) + len(kb.COMPLIANCE_DOCS)
    ids = {r.id for r in rows(Session, KnowledgeChunk)}
    assert "bench_retired" not in ids and "bench_it_services" in ids


# ── Item 7: shared stores never receive tenant-only data ──
# Marker strings stand in for tenant data: uploaded document text,
# questionnaire answers and evaluation details. After everything that writes
# tenant data has run, no shared store may contain any of them.

MARKERS = {
    "client": "ZZ-CLIENT-ACME-PRIVATE",  # client profile (evaluation input)
    "explanation": "ZZ-EXPLANATION-PRIVATE",  # meta-agent output
    "red_flag": "ZZ-REDFLAG-PRIVATE",  # agent output
    "document": "ZZ-DOCUMENT-TEXT-PRIVATE",  # uploaded document text
    "answer": "ZZ-QUESTIONNAIRE-ANSWER-PRIVATE",  # questionnaire answer
}


def _shared_state(Session) -> list:
    return [
        (r.id, r.collection, r.document, r.meta) for r in rows(Session, KnowledgeChunk)
    ]


def _shared_dump(Session) -> str:
    return json.dumps(_shared_state(Session), default=str)


@pytest.fixture
def shared_redis(monkeypatch):
    """Fake Redis for the app; a second client on the same server reads it back."""
    server = fakeredis.FakeServer()
    monkeypatch.setattr(
        cache,
        "_redis_client",
        fakeredis.FakeAsyncRedis(server=server, decode_responses=True),
    )
    monkeypatch.setattr(cache, "_redis_available", True)
    return fakeredis.FakeRedis(server=server, decode_responses=True)


def _cert_cache_dump(Session) -> str:
    from sqlalchemy import select

    from app.db.models import CertCache

    async def go():
        async with Session() as s:
            rows = (await s.execute(select(CertCache))).scalars().all()
            return [
                {c.name: getattr(r, c.name) for c in CertCache.__table__.columns}
                for r in rows
            ]

    return json.dumps(asyncio.run(go()), default=str)


def _redis_dump(redis) -> str:
    return json.dumps({k: redis.get(k) for k in redis.keys("*")})


def test_an_evaluation_writes_no_tenant_data_to_shared_stores(
    store, shared_redis, Session, monkeypatch
):
    """The real pipeline, with real RAG and cert-cache writes, for a run whose
    inputs and outputs are full of tenant markers."""
    import test_api
    from sqlalchemy import select

    from app.db.models import Evaluation, Job
    from app.orchestrator import pipeline as pipeline_module
    from app.orchestrator import sources
    from app.workflows import activities

    seeded = _shared_state(Session)
    monkeypatch.setattr(activities, "AsyncSessionLocal", Session)

    agents = {
        name: test_api.agent_output(
            red_flags=[f"[HIGH] {MARKERS['red_flag']}"],
            explanation=MARKERS["explanation"],
        )
        for name in (
            "financial",
            "compliance",
            "operational",
            "reputation",
            "strategic",
        )
    }

    async def discover(_name):
        return dict(test_api.DISCOVERED)

    def make_agent(name):
        async def agent(state):
            return dict(agents[name])

        return agent

    async def meta(state):
        return {
            "final_recommendation": "REVIEW",
            "composite_score": 70.0,
            "risk_score": 60.0,
            "fit_score": 65.0,
            "aggregate_confidence": 0.8,
            "final_explanation": f"{MARKERS['explanation']} for {MARKERS['client']}",
            "all_red_flags": [f"[HIGH] {MARKERS['red_flag']}"],
        }

    monkeypatch.setattr(
        sources,
        "scrape_vendor_financials",
        lambda vendor: {"industry": "Software", "ebitda": 1e9},
    )
    monkeypatch.setattr(
        sources,
        "scrape_vendor_compliance",
        lambda name, industry=None: {
            "ofac_status": "clear",
            "ofac_clear": True,
            "ofac_matches": [],
            "news_red_flags": [],
            "recent_news": [],
            "industry": industry,
        },
    )
    monkeypatch.setattr(sources, "discover_certifications", discover)
    monkeypatch.setattr(pipeline_module, "run_meta_agent", meta)
    for name in agents:
        monkeypatch.setattr(pipeline_module, f"run_{name}_agent", make_agent(name))

    profile = {
        **test_api.CLIENT_PROFILE,
        "company_name": MARKERS["client"],
        "priorities": [MARKERS["client"]],
    }

    async def run():
        async with Session() as s:
            s.add(
                Job(org_id=ORG, job_id="job-iso", vendor_name="Okta", status="pending")
            )
            await s.commit()
        await test_api.REAL_PIPELINE(
            job_id="job-iso",
            vendor=identity.unlisted("Okta"),
            client_profile=profile,
            weights={},
            evaluation_id="eval-iso",
            org_id=ORG,
        )
        async with Session() as s:
            job = (await s.execute(select(Job))).scalar_one()
            evals = (await s.execute(select(Evaluation))).scalars().all()
            return job, evals

    job, evals = asyncio.run(run())

    # The run really happened and really wrote tenant data where it belongs
    assert job.status == "complete", job.error
    assert [e.org_id for e in evals] == [ORG]
    assert MARKERS["explanation"] in (evals[0].final_explanation or "")
    [tenant] = rows(Session, EvaluationEmbedding)
    assert tenant.id == "eval-iso" and tenant.org_id == tenant.meta["org_id"] == ORG
    assert MARKERS["explanation"] in tenant.document

    # cert_cache (SQL and Redis) holds the public discovery result and nothing else
    cert_row = _cert_cache_dump(Session)
    redis_dump = _redis_dump(shared_redis)
    # The SQL copy was written, under the company's key (ADR 0024)
    from app.services.cache import cert_cache_key

    assert f'"vendor_name": "{cert_cache_key("unlisted:okta")}"' in cert_row
    assert redis_dump != "{}"  # and the Redis copy
    for field, value in test_api.DISCOVERED.items():
        assert json.dumps(value) in cert_row, field
    for marker in MARKERS.values():
        assert marker not in cert_row and marker not in redis_dump
        assert marker not in _shared_dump(Session)
    assert _shared_state(Session) == seeded  # shared collections unchanged


def test_documents_and_answers_write_nothing_to_shared_stores(
    store, shared_redis, Session, tmp_path, monkeypatch
):
    """A real parse of a synthetic SOC 2 report, plus a questionnaire answer:
    tenant data that must stay in the tenant tables."""
    from datetime import UTC, datetime, timedelta

    import test_documents_parser as docs

    from app.db.models import QuestionnaireAnswer, VendorDocument, VendorEngagement
    from app.services.documents import extraction, pipeline
    from app.settings import settings

    seeded = _shared_state(Session)
    root = tmp_path / "documents"
    monkeypatch.setattr(settings, "document_storage_dir", str(root))
    monkeypatch.setattr(pipeline, "AsyncSessionLocal", Session)
    monkeypatch.setattr(pipeline, "_today", lambda: docs.TODAY)
    llm = docs.FakeLLM(reply=docs.extraction_of("soc2_type2_clean"))
    monkeypatch.setattr(extraction, "get_llm", lambda **kw: llm)

    data = docs.pdf("soc2_type2_clean")
    page_text = " ".join(
        docs.pages_of("soc2_type2_clean")[0].split()[:12]
    )  # real document text

    async def setup():
        async with Session() as s:
            eng = VendorEngagement(
                org_id=ORG,
                vendor_name="Northwind",
                company_name="Acme",
                invite_token_hash="1" * 64,
                invite_expires_at=datetime.now(UTC) + timedelta(days=1),
            )
            s.add(eng)
            await s.flush()
            doc = VendorDocument(
                org_id=ORG,
                engagement_id=eng.id,
                filename="soc2.pdf",
                content_type="application/pdf",
                size_bytes=len(data),
                sha256="1" * 64,
                storage_key=f"{ORG}/{eng.id}/soc2.pdf",
            )
            s.add(doc)
            await s.flush()
            s.add(
                QuestionnaireAnswer(
                    org_id=ORG,
                    engagement_id=eng.id,
                    question_id="IAM-01",
                    value={"answer": MARKERS["answer"]},
                    source_document_id=doc.id,
                    source_quote=MARKERS["document"],
                    status="accepted",
                )
            )
            await s.commit()
            path = root / doc.storage_key
            path.parent.mkdir(parents=True)
            path.write_bytes(data)
            return doc.id

    doc_id = asyncio.run(setup())
    asyncio.run(pipeline.parse_document(doc_id, ORG))

    async def parsed():
        async with Session() as s:
            return await s.get(VendorDocument, doc_id)

    doc = asyncio.run(parsed())
    assert doc.parse_status == "parsed"  # the tenant data really exists
    auditor = doc.extracted["fields"]["auditor_firm"]["value"]

    tenant_strings = [*MARKERS.values(), auditor, page_text]
    shared = (
        _shared_dump(Session) + _cert_cache_dump(Session) + _redis_dump(shared_redis)
    )
    for text in tenant_strings:
        assert text not in shared, text
    assert _shared_state(Session) == seeded
    assert rows(Session, EvaluationEmbedding) == []  # documents never enter RAG
    assert _cert_cache_dump(Session) == "[]" and _redis_dump(shared_redis) == "{}"


def test_shared_collections_are_written_only_by_the_seed():
    """Static guard: only the seed writes to the shared collections."""
    import inspect
    import re

    from app.services import knowledge_base

    # rag_service never writes to them itself
    assert not re.findall(
        r"\.(benchmarks|compliance)\.(add|upsert|update|delete)\(",
        inspect.getsource(rag_service),
    )
    shared = r"\.(benchmarks|compliance)\.(add|upsert|update|delete)\("
    writes = re.findall(shared, inspect.getsource(knowledge_base))
    seed = re.findall(shared, inspect.getsource(knowledge_base.seed))
    assert writes and len(writes) == len(seed)


# ── On Postgres: pgvector, as the app role, under row-level security ──


def test_pgvector_ranks_as_the_exact_store_does_and_keeps_orgs_apart(
    rls_urls, monkeypatch
):
    """make test-postgres / CI: the `<=>` query path, not the SQLite fallback."""
    from app.services import knowledge_base as kb

    owner_url, app_url = rls_urls

    async def go():
        owner_engine, owner = await make_sessionmaker(owner_url)
        app_engine, app_sessions = await make_sessionmaker(app_url)
        try:
            await kb.seed(kb.db_collections(owner))  # the owner seeds
            use_rag_store(monkeypatch, app_sessions, seed=False)
            await rag_service.store_evaluation("eval-a", result("Initech"), org_id=ORG)
            await rag_service.store_evaluation(
                "eval-b", result("Globex"), org_id=OTHER_ORG
            )
            memory = kb.memory_collections()
            await kb.seed(memory)
            db_trace = await kb.retrieve(
                kb.db_collections(app_sessions),
                "Okta",
                "Healthcare",
                "compliance",
                ORG,
                rank=None,
            )
            mem_trace = await kb.retrieve(
                memory, "Okta", "Healthcare", "compliance", ORG, rank=None
            )
            ours = await rag_service.retrieve_context(
                vendor_name="Okta",
                industry="IT Services",
                domain="financial",
                org_id=ORG,
            )
            return db_trace, mem_trace, ours
        finally:
            await owner_engine.dispose()
            await app_engine.dispose()

    db_trace, mem_trace, ours = asyncio.run(go())
    shared = (kb.BENCHMARKS, kb.COMPLIANCE)
    for db_q, mem_q in zip(db_trace.queries, mem_trace.queries, strict=True):
        if db_q.collection in shared:
            assert [h.id for h in db_q.hits] == [h.id for h in mem_q.hits]
            for a, b in zip(db_q.hits, mem_q.hits, strict=True):
                assert abs(a.distance - b.distance) < 1e-3
    assert "Initech" in ours and "Globex" not in ours
