"""
Retrieval traces for eval runs (ADR 0036): knowledge_base.retrieve, the
eval store and tests/eval/retrieval.py, and the harness's retrieval command.

The eval store is in memory (vector_store.MemoryCollection); production's
store is a test database of its own (conftest.use_rag_store).
"""

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from auth_tokens import ORG, OTHER_ORG
from conftest import make_sessionmaker, use_rag_store
from test_eval_harness import CASE, FakeLive, fake_agents

from app.services import knowledge_base as kb
from app.services import rag_service

if "eval_harness" in sys.modules:
    harness = sys.modules["eval_harness"]
else:  # pragma: no cover - test_eval_harness loads it first
    _spec = importlib.util.spec_from_file_location(
        "eval_harness", Path(__file__).parent / "eval" / "harness.py"
    )
    harness = importlib.util.module_from_spec(_spec)
    sys.modules["eval_harness"] = harness
    _spec.loader.exec_module(harness)
retrieval = harness._sibling("retrieval")

BACKEND = Path(__file__).resolve().parents[1]


def run(coro):
    return asyncio.run(coro)


def retrieve(*args, **kwargs):
    return run(kb.retrieve(*args, **kwargs))


@pytest.fixture(scope="module")
def shared_store():
    """A seeded eval store; tests that write past evaluations use `store`."""
    with retrieval.eval_store() as store:
        yield store


@pytest.fixture
def store():
    with retrieval.eval_store() as fresh:
        yield fresh


def past(store, eval_id, org, vendor, score=70.0):
    run(
        store.evaluations.upsert(
            ids=[eval_id],
            documents=[f"Vendor: {vendor}\nIT Services risk evaluation"],
            metadatas=[
                {
                    "org_id": org,
                    "vendor_name": vendor,
                    "recommendation": "REVIEW",
                    "composite_score": score,
                }
            ],
        )
    )


def by_collection(result):
    return {q.collection: q for q in result.queries}


# ── knowledge_base.retrieve ───────────────────────────────────────────────────


def test_the_trace_ranks_every_chunk_and_marks_the_one_in_the_prompt(shared_store):
    got = retrieve(shared_store, "Okta", "IT Services", "financial", ORG, rank=None)
    queries = by_collection(got)
    bench = queries[kb.BENCHMARKS]
    assert bench.text == "IT Services financial financial benchmarks scores averages"
    assert bench.where == {"type": "financial_benchmark"}
    assert {h.id for h in bench.hits} == {d["id"] for d in kb.BENCHMARK_DOCS}
    distances = [h.distance for h in bench.hits]
    assert distances == sorted(distances)  # nearest first
    assert bench.used == [bench.hits[0].id] == ["bench_it_services"]
    comp = queries[kb.COMPLIANCE]
    assert {h.id for h in comp.hits} == {d["id"] for d in kb.COMPLIANCE_DOCS}
    assert comp.used == [comp.hits[0].id]
    # The text of exactly the used chunks is in the block
    texts = {d["id"]: d["text"] for d in kb.BENCHMARK_DOCS + kb.COMPLIANCE_DOCS}
    for chunk, text in texts.items():
        assert (text in got.context) == (chunk in bench.used + comp.used), chunk


def test_the_context_does_not_depend_on_how_many_chunks_are_ranked(shared_store):
    for domain in ("financial", "operational", "strategic"):
        one = retrieve(shared_store, "Okta", "Healthcare", domain, ORG)
        every = retrieve(shared_store, "Okta", "Healthcare", domain, ORG, rank=None)
        assert one.context == every.context
        assert len(by_collection(one)[kb.BENCHMARKS].hits) == 1
        assert len(by_collection(every)[kb.BENCHMARKS].hits) == len(kb.BENCHMARK_DOCS)


@pytest.mark.parametrize(
    ("industry", "domain"),
    [
        ("IT Services", "financial"),
        ("Software - Infrastructure", "operational"),
        ("Healthcare", "compliance"),
        ("Manufacturing", "strategic"),
        (None, "reputation"),
    ],
)
def test_the_eval_store_retrieves_what_production_retrieves(
    shared_store, industry, domain, db_url, monkeypatch
):
    """The eval measures production: same texts, same retrieval, same block."""
    engine, sessions = run(make_sessionmaker(db_url))
    use_rag_store(monkeypatch, sessions)
    org = str(uuid.uuid4())  # no past evaluations in either store
    production = run(
        rag_service.retrieve_context(
            vendor_name="Okta", industry=industry, domain=domain, org_id=org
        )
    )
    run(engine.dispose())
    assert production == retrieve(shared_store, "Okta", industry, domain, org).context


def test_compliance_requirements_reach_only_their_domains(shared_store):
    for domain in ("financial", "compliance", "operational", "reputation", "strategic"):
        got = retrieve(shared_store, "Okta", "IT Services", domain, ORG)
        asked = kb.COMPLIANCE in by_collection(got)
        assert asked == (domain in kb.COMPLIANCE_DOMAINS), domain
        assert ("COMPLIANCE REQUIREMENTS" in got.context) == asked


def test_an_org_with_no_past_evaluations_asks_nothing_and_says_so(shared_store):
    q = by_collection(retrieve(shared_store, "Okta", "IT Services", "financial", ORG))[
        kb.PAST_EVALUATIONS
    ]
    assert q.hits == [] and q.used == []
    assert q.note == "this org has no past evaluations"


def test_past_evaluations_come_from_the_org_only_and_never_the_vendor_itself(store):
    past(store, "mine-1", ORG, "Initech")
    past(store, "mine-2", ORG, "Okta")  # the vendor being evaluated
    past(store, "theirs-1", OTHER_ORG, "Globex")
    got = retrieve(store, "okta ", "IT Services", "financial", ORG)
    q = by_collection(got)[kb.PAST_EVALUATIONS]
    assert q.where == {"org_id": ORG}
    assert {h.id for h in q.hits} == {"mine-1", "mine-2"}  # never another org's
    assert q.used == ["mine-1"]
    assert q.note == "dropped 1 evaluation(s) of this vendor"
    assert "Initech: REVIEW | Score: 70/100" in got.context
    assert "Globex" not in got.context and "theirs-1" not in json.dumps(got.as_dict())


def test_past_evaluations_keep_at_most_the_limit(store):
    for i in range(kb.PAST_EVAL_LIMIT + 3):
        past(store, f"e{i}", ORG, f"Vendor {i}")
    q = by_collection(retrieve(store, "Okta", "IT Services", "financial", ORG))[
        kb.PAST_EVALUATIONS
    ]
    assert len(q.hits) == kb.PAST_EVAL_LIMIT + 3
    assert q.used == [h.id for h in q.hits[: kb.PAST_EVAL_LIMIT]]


def test_a_failed_query_is_traced_and_the_prompt_goes_without_that_part(
    store, monkeypatch
):
    async def broken(*_a, **_k):
        raise RuntimeError("index unreadable")

    monkeypatch.setattr(store.benchmarks, "query", broken)
    got = retrieve(store, "Okta", "IT Services", "financial", ORG)
    bench, comp = by_collection(got)[kb.BENCHMARKS], by_collection(got)[kb.COMPLIANCE]
    assert bench.error == "index unreadable" and bench.used == []
    assert "INDUSTRY BENCHMARKS" not in got.context
    assert comp.used and "COMPLIANCE REQUIREMENTS" in got.context


def test_nothing_found_gives_an_empty_block(store, monkeypatch):
    async def nothing(*_a, **_k):
        return []

    for part in (store.benchmarks, store.compliance):
        monkeypatch.setattr(part, "query", nothing)
    got = retrieve(store, "Okta", "IT Services", "financial", ORG)
    assert got.context == ""
    assert [q.collection for q in got.queries] == [
        kb.BENCHMARKS,
        kb.COMPLIANCE,
        kb.PAST_EVALUATIONS,
    ]


def test_retrieval_traces_are_plain_json(shared_store):
    got = retrieve(shared_store, "Okta", "IT Services", "strategic", ORG, rank=None)
    assert json.loads(json.dumps(got.as_dict())) == got.as_dict()
    for q in got.as_dict()["queries"]:
        for hit in q["hits"]:
            assert hit["distance"] == round(hit["distance"], kb.DISTANCE_DIGITS)


# ── TracingSource and the harness ─────────────────────────────────────────────


def test_tracing_answers_from_the_snapshot_and_says_when_today_differs(
    tmp_path, shared_store
):
    """FakeLive's contexts are not what retrieval gives: replay keeps them."""
    run(harness.record(CASE, root=tmp_path, live=FakeLive()))
    source = retrieval.TracingSource(
        harness.ReplaySource(harness.load_snapshot(CASE, tmp_path)), shared_store
    )
    got = run(source.rag_context("Okta", "Software", "financial", harness.EVAL_ORG))
    assert got == "benchmarks for financial"  # the recorded answer, unchanged
    [t] = source.traces
    assert t["agent"] == "financial" and t["industry"] == "Software"
    assert t["context"] == "benchmarks for financial"
    assert t["reproduced"] is False
    assert t["retrieved_context"].startswith("\n\n" + "=" * 50)


def test_a_reproduced_context_has_no_second_copy(shared_store):
    today = retrieve(shared_store, "Okta", "IT Services", "compliance", ORG).context
    t = run(
        retrieval.trace(shared_store, today, "Okta", "IT Services", "compliance", ORG)
    )
    assert t["reproduced"] is True and "retrieved_context" not in t
    assert t["context"] == today


def test_the_retrieval_command_traces_every_agent_of_every_case(tmp_path, shared_store):
    run(harness.record(CASE, root=tmp_path, live=FakeLive()))
    body = run(harness.retrieval([CASE], shared_store, root=tmp_path))
    traces = body["cases"]["case-x"]
    assert [t["agent"] for t in traces] == list(harness.pipeline.AGENTS)
    s = body["summary"]
    assert s["cases"] == 1 and s["calls"] == len(harness.pipeline.AGENTS)
    # FakeLive recorded made-up contexts: none is what retrieval gives today
    assert s["reproduced"] == 0
    assert s["not_reproduced"] == [f"case-x {a}" for a in harness.pipeline.AGENTS]
    assert s["errors"] == []
    assert sum(s["chunks_used"]["financial"][kb.BENCHMARKS].values()) == 1


def test_replay_traces_retrieval_only_when_asked(tmp_path, monkeypatch, shared_store):
    fake_agents(monkeypatch, {})
    run(harness.record(CASE, root=tmp_path, live=FakeLive()))
    plain = run(harness.replay(CASE, root=tmp_path, secure=False))
    traced = run(harness.replay(CASE, root=tmp_path, secure=False, store=shared_store))
    assert "retrieval" not in plain
    assert [t["agent"] for t in traced["retrieval"]] == list(harness.pipeline.AGENTS)
    # Tracing changes nothing the agents saw or decided
    assert traced["collected"] == plain["collected"]
    assert traced["result"]["agent_scores"] == plain["result"]["agent_scores"]


def test_every_committed_snapshot_reproduces_its_recorded_context(shared_store):
    """
    The knowledge base or retrieval changed and the recorded contexts are
    now stale when this fails: an eval would measure the old retrieval. Say
    so in the PR, and record the affected cases again.
    """
    cases = harness.load_cases()
    ids = [c for c in cases if harness.snapshot_path(c).exists()]
    assert len(ids) >= 90
    body = run(harness.retrieval([cases[c] for c in ids], shared_store))
    s = body["summary"]
    assert s["errors"] == []
    assert s["not_reproduced"] == []
    assert s["reproduced"] == s["calls"] == len(ids) * len(harness.pipeline.AGENTS)


def test_the_cli_writes_one_file_and_skips_unrecorded_cases_under_all(
    tmp_path, monkeypatch, capsys
):
    cases = harness.load_cases()
    unrecorded = [c for c in cases if not harness.snapshot_path(c).exists()]
    recorded = [c for c in cases if harness.snapshot_path(c).exists()][:2]
    monkeypatch.setattr(
        harness,
        "load_cases",
        lambda: {c: cases[c] for c in recorded + unrecorded[:1]},
    )
    assert harness.main(["retrieval", "--all", "--out", str(tmp_path)]) == 0
    body = json.loads((tmp_path / "retrieval.json").read_text())
    assert sorted(body["cases"]) == sorted(recorded)
    assert body["summary"]["no_snapshot"] == unrecorded[:1]
    out = capsys.readouterr().out
    assert f"have no snapshot yet: {unrecorded[0]}" in out
    assert "10 of 10 agent retrievals in 2 case(s) reproduce" in out
    # A named case without a snapshot is an error, not a skip
    assert harness.main(["retrieval", unrecorded[0], "--out", str(tmp_path)]) == 2


def test_the_cli_fails_when_a_context_is_not_reproduced(tmp_path, monkeypatch, capsys):
    run(harness.record(CASE, root=tmp_path, live=FakeLive()))
    monkeypatch.setattr(harness, "load_cases", lambda: {"case-x": CASE})
    monkeypatch.setattr(harness, "SNAPSHOTS", tmp_path)
    monkeypatch.setattr(
        harness, "snapshot_path", lambda c, root=tmp_path: tmp_path / f"{c}.json"
    )
    monkeypatch.setattr(
        harness,
        "load_snapshot",
        lambda case, root=tmp_path: harness.Snapshot.load(
            tmp_path / f"{case['id']}.json"
        ),
    )
    assert harness.main(["retrieval", "--all", "--out", str(tmp_path / "out")]) == 1
    err = capsys.readouterr().err
    assert "case-x financial: retrieval today differs from the snapshot" in err


def test_the_retrieval_command_never_opens_the_production_store(tmp_path):
    """rag_service is the production store, in the database; the eval uses its own."""
    from conftest import TEST_ENV

    cases = harness.load_cases()
    case = next(c for c in cases if harness.snapshot_path(c).exists())
    code = (
        "import runpy, sys; g = runpy.run_path('tests/eval/harness.py', run_name='x'); "
        f"code = g['main'](['retrieval', {case!r}, '--out', {str(tmp_path)!r}]); "
        "print(code, 'app.services.rag_service' in sys.modules)"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=BACKEND,
        env={**os.environ, **TEST_ENV},
        check=False,
        timeout=300,
    )
    assert out.stdout.strip().splitlines()[-1] == "0 False", out.stderr[-2000:]
    assert (tmp_path / "retrieval.json").exists()
