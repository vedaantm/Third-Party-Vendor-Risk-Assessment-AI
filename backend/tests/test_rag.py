"""
RAG data split by tenant (Phase 1 items 6 and 7, ADR 0010).

  - past evaluations carry org_id, and every read filters on it; a read or
    write without an org raises instead of falling back to unfiltered;
  - industry_benchmarks and compliance_requirements stay shared;
  - the one-off backfill tags pre-tenancy entries;
  - the shared stores (both shared collections, cert_cache in SQL and Redis)
    never receive tenant-only data.

Each test gets its own Chroma directory under tmp_path, never backend/chroma_db.
"""

import asyncio
import json

import chromadb
import fakeredis
import pytest
from auth_tokens import ORG, OTHER_ORG, bearer

from app.services import cache, rag_service
from app.services.companies import identity
from app.services.rag_service import MissingOrgError

SHARED = {
    "_benchmarks": "industry_benchmarks",
    "_compliance_kb": "compliance_requirements",
}


def _collection(client, name):
    return client.get_or_create_collection(
        name=name,
        embedding_function=rag_service._embedding_fn,
        metadata={"hnsw:space": "cosine"},
    )


@pytest.fixture
def store(tmp_path, monkeypatch):
    """rag_service on a fresh, seeded Chroma directory of its own."""
    client = chromadb.PersistentClient(path=str(tmp_path / "chroma"))
    for attr, name in {**SHARED, "_evaluations": rag_service.PAST_EVALUATIONS}.items():
        monkeypatch.setattr(rag_service, attr, _collection(client, name))
    rag_service._seed_benchmarks()
    return client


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


def context(org_id, vendor="Okta", industry="IT Services", domain="financial"):
    return rag_service.retrieve_context(
        vendor_name=vendor, industry=industry, domain=domain, org_id=org_id
    )


# ── Item 6: past evaluations are per org ──────────────────


def test_one_orgs_evaluation_is_never_retrieved_for_another(store):
    rag_service.store_evaluation("eval-a", result("Initech Cloud"), org_id=ORG)
    ours = context(ORG)
    theirs = context(OTHER_ORG)
    assert "Initech Cloud" in ours and "PAST EVALUATIONS" in ours
    assert "Initech Cloud" not in theirs and "PAST EVALUATIONS" not in theirs


def test_an_org_gets_its_own_evaluations_even_when_others_have_more(store):
    # Without the filter, OTHER_ORG's 12 nearer entries would fill the top 10
    for i in range(12):
        rag_service.store_evaluation(
            f"eval-b{i}", result(f"Globex Vendor {i}"), org_id=OTHER_ORG
        )
    rag_service.store_evaluation("eval-a", result("Initech Cloud"), org_id=ORG)
    ours = context(ORG)
    assert "Initech Cloud" in ours and "Globex Vendor" not in ours
    assert "Initech Cloud" not in context(OTHER_ORG)


def test_every_stored_entry_carries_its_org(store):
    rag_service.store_evaluation("eval-a", result("A"), org_id=ORG)
    rag_service.store_evaluation("eval-b", result("B"), org_id=OTHER_ORG.upper())
    got = rag_service._evaluations.get(include=["metadatas"])
    orgs = dict(zip(got["ids"], [m["org_id"] for m in got["metadatas"]], strict=True))
    assert orgs == {"eval-a": ORG, "eval-b": OTHER_ORG}  # canonical spelling


@pytest.mark.parametrize("org_id", [None, "", "not-a-uuid", 123])
def test_retrieval_without_a_valid_org_raises_and_queries_nothing(
    store, monkeypatch, org_id
):
    rag_service.store_evaluation("eval-a", result("Initech Cloud"), org_id=ORG)

    def no_query(*a, **kw):
        raise AssertionError("queried without an org")

    for attr in ("_benchmarks", "_compliance_kb", "_evaluations"):
        monkeypatch.setattr(getattr(rag_service, attr), "query", no_query)
    with pytest.raises(MissingOrgError):
        context(org_id)


def test_retrieval_requires_the_org_argument(store):
    with pytest.raises(TypeError):
        rag_service.retrieve_context(
            vendor_name="Okta",
            industry="IT Services",  # type: ignore[call-arg]
            domain="financial",
        )


@pytest.mark.parametrize("org_id", [None, "", "not-a-uuid"])
def test_storing_without_a_valid_org_raises_and_writes_nothing(store, org_id):
    with pytest.raises(MissingOrgError):
        rag_service.store_evaluation("eval-x", result("X"), org_id=org_id)
    assert rag_service._evaluations.count() == 0


def test_shared_benchmarks_are_returned_for_both_orgs(store):
    for org in (ORG, OTHER_ORG):
        text = context(org, domain="compliance")
        assert "INDUSTRY BENCHMARKS (IT Services)" in text
        assert "COMPLIANCE REQUIREMENTS (IT Services)" in text
    assert context(ORG, domain="compliance") == context(OTHER_ORG, domain="compliance")


def test_stats_count_only_the_callers_evaluations(store):
    rag_service.store_evaluation("eval-a", result("A"), org_id=ORG)
    for i in range(3):
        rag_service.store_evaluation(f"eval-b{i}", result(f"B{i}"), org_id=OTHER_ORG)
    assert rag_service.get_collection_stats(org_id=ORG)["vendor_evaluations"] == 1
    assert rag_service.get_collection_stats(org_id=OTHER_ORG)["vendor_evaluations"] == 3
    with pytest.raises(MissingOrgError):
        rag_service.get_collection_stats(org_id=None)


def test_rag_stats_endpoint_is_per_org(store):
    import httpx

    import main_api

    rag_service.store_evaluation("eval-b", result("B"), org_id=OTHER_ORG)

    async def get(org):
        transport = httpx.ASGITransport(app=main_api.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            return (await c.get("/api/v1/rag/stats", headers=bearer(org_id=org))).json()

    assert asyncio.run(get(ORG))["vendor_evaluations"] == 0
    assert asyncio.run(get(OTHER_ORG))["vendor_evaluations"] == 1


# ── Item 6: backfill of pre-tenancy entries ───────────────


@pytest.fixture
def legacy_store(tmp_path):
    """A store as the app left it before item 6: entries without org_id."""
    path = tmp_path / "legacy-chroma"
    col = _collection(
        chromadb.PersistentClient(path=str(path)), rag_service.PAST_EVALUATIONS
    )
    col.upsert(
        ids=["eval-old1", "eval-old2"],
        documents=["Vendor: Old1", "Vendor: Old2"],
        metadatas=[
            {"vendor_name": "Old1", "composite_score": 70.0},
            {"vendor_name": "Old2", "composite_score": 55.0},
        ],
    )
    col.upsert(
        ids=["eval-new"],
        documents=["Vendor: New"],
        metadatas=[{"vendor_name": "New", "org_id": OTHER_ORG}],
    )
    return path


def _metas(path):
    col = chromadb.PersistentClient(path=str(path)).get_collection(
        rag_service.PAST_EVALUATIONS
    )
    got = col.get(include=["metadatas"])
    return dict(zip(got["ids"], got["metadatas"], strict=True))


def test_backfill_dry_run_changes_nothing(legacy_store):
    from scripts.tag_past_evaluations import main

    before = _metas(legacy_store)
    assert main(["--path", str(legacy_store)]) == {
        "total": 3,
        "untagged": 2,
        "tagged": 0,
    }
    assert _metas(legacy_store) == before


def test_backfill_tags_only_untagged_entries_with_the_default_org(legacy_store):
    from app.settings import settings
    from scripts.tag_past_evaluations import main

    assert main(["--path", str(legacy_store), "--apply"]) == {
        "total": 3,
        "untagged": 2,
        "tagged": 2,
    }
    metas = _metas(legacy_store)
    default = str(settings.default_org_id)
    assert metas["eval-old1"] == {
        "vendor_name": "Old1",
        "composite_score": 70.0,
        "org_id": default,
    }
    assert (
        metas["eval-old2"]["org_id"] == default
        and metas["eval-old2"]["vendor_name"] == "Old2"
    )
    assert metas["eval-new"] == {"vendor_name": "New", "org_id": OTHER_ORG}  # untouched
    # Idempotent: a second run finds nothing to do
    assert main(["--path", str(legacy_store), "--apply"]) == {
        "total": 3,
        "untagged": 0,
        "tagged": 0,
    }


NOTHING = {"total": 0, "untagged": 0, "tagged": 0}


@pytest.mark.parametrize("apply", [[], ["--apply"]])
def test_backfill_on_a_missing_path_creates_nothing(tmp_path, monkeypatch, apply):
    # A wrong path (e.g. CHROMA_PATH=./chroma_db run from the wrong folder)
    # must not leave an empty store behind, or open a client at all
    from scripts.tag_past_evaluations import main

    def no_client(*a, **kw):
        raise AssertionError("opened a Chroma client")

    monkeypatch.setattr(chromadb, "PersistentClient", no_client)
    missing = tmp_path / "chroma_db"
    assert main(["--path", str(missing), *apply]) == NOTHING
    assert not missing.exists()


def test_backfill_on_an_empty_directory_leaves_it_empty(tmp_path):
    from scripts.tag_past_evaluations import main

    empty = tmp_path / "chroma_db"
    empty.mkdir()
    assert main(["--path", str(empty), "--apply"]) == NOTHING
    assert list(empty.iterdir()) == []


def test_backfill_on_a_store_without_the_collection_is_a_no_op(tmp_path):
    from scripts.tag_past_evaluations import main

    path = tmp_path / "chroma_db"
    _collection(chromadb.PersistentClient(path=str(path)), "industry_benchmarks")
    assert main(["--path", str(path), "--apply"]) == NOTHING
    names = {
        c.name for c in chromadb.PersistentClient(path=str(path)).list_collections()
    }
    assert names == {"industry_benchmarks"}


def test_backfill_refuses_the_real_store_before_opening_it(monkeypatch):
    # The guard runs before chromadb is touched: the real directory is never opened
    from app.services.chroma_paths import REAL_CHROMA_DIR
    from scripts.tag_past_evaluations import main

    def no_client(*a, **kw):
        raise AssertionError("opened a Chroma client")

    monkeypatch.setattr(chromadb, "PersistentClient", no_client)
    with pytest.raises(RuntimeError, match="Refusing to open the real ChromaDB"):
        main(["--path", str(REAL_CHROMA_DIR), "--apply"])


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


def _shared_chroma_dump() -> str:
    parts = []
    for attr in SHARED:
        got = getattr(rag_service, attr).get(include=["documents", "metadatas"])
        parts.append(json.dumps(got, default=str))
    return "\n".join(parts)


def _seeded_shared_state() -> dict:
    return {
        attr: getattr(rag_service, attr).get(include=["documents", "metadatas"])
        for attr in SHARED
    }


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


@pytest.fixture
def Session(db_url):
    from conftest import make_sessionmaker

    engine, Session = asyncio.run(make_sessionmaker(db_url))
    yield Session
    asyncio.run(engine.dispose())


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

    from app.api import routes
    from app.db.models import Evaluation, Job
    from app.orchestrator import pipeline as pipeline_module
    from app.orchestrator import sources

    seeded = _seeded_shared_state()
    monkeypatch.setattr(routes, "AsyncSessionLocal", Session)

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

    async def sleep(_s):
        return None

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
        pipeline_module, "asyncio", type("A", (), {"sleep": staticmethod(sleep)})
    )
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
    tenant = rag_service._evaluations.get(include=["documents", "metadatas"])
    assert tenant["ids"] == ["eval-iso"] and tenant["metadatas"][0]["org_id"] == ORG
    assert MARKERS["explanation"] in tenant["documents"][0]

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
        assert marker not in _shared_chroma_dump()
    assert _seeded_shared_state() == seeded  # shared collections unchanged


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

    seeded = _seeded_shared_state()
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
        _shared_chroma_dump() + _cert_cache_dump(Session) + _redis_dump(shared_redis)
    )
    for text in tenant_strings:
        assert text not in shared, text
    assert _seeded_shared_state() == seeded
    assert rag_service._evaluations.count() == 0  # documents never enter RAG
    assert _cert_cache_dump(Session) == "[]" and _redis_dump(shared_redis) == "{}"


def test_shared_collections_are_written_only_by_the_seed():
    """Static guard: only the seed writes to the shared collections."""
    import inspect
    import re

    from app.services import knowledge_base

    # rag_service never writes to them itself
    assert not re.findall(
        r"(_benchmarks|_compliance_kb)\.(add|upsert|update|delete)\(",
        inspect.getsource(rag_service),
    )
    shared = r"\.(benchmarks|compliance)\.(add|upsert|update|delete)\("
    writes = re.findall(shared, inspect.getsource(knowledge_base))
    seed = re.findall(shared, inspect.getsource(knowledge_base.seed))
    assert writes and len(writes) == len(seed)
