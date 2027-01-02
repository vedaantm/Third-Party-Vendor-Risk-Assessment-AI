"""
The retrieval test set (ADR 0037): tests/eval/retrieval_set.json and
tests/eval/retrieval_set.py. Runs on throwaway in-memory eval stores; the
production database is never opened.
"""

import asyncio
import copy
import dataclasses
import importlib.util
import json
import sys
import uuid
from pathlib import Path

import pytest
from auth_tokens import ORG
from conftest import make_sessionmaker, use_rag_store

from app.services import knowledge_base as kb
from app.services import rag_service

EVAL = Path(__file__).parent / "eval"
if "eval_retrieval_set" in sys.modules:
    rset = sys.modules["eval_retrieval_set"]
else:
    _spec = importlib.util.spec_from_file_location(
        "eval_retrieval_set", EVAL / "retrieval_set.py"
    )
    rset = importlib.util.module_from_spec(_spec)
    sys.modules["eval_retrieval_set"] = rset
    _spec.loader.exec_module(rset)

RAW = json.loads(rset.SET.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def committed():
    return rset.load()


@pytest.fixture(scope="module")
def body(committed):
    return rset.run(committed)


def write(tmp_path, change):
    """The committed set with change(raw) applied, as a file."""
    raw = copy.deepcopy(RAW)
    change(raw)
    path = tmp_path / "set.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    return path


def group(raw, name):
    return next(g for g in raw["groups"] if g["group"] == name)


# ── The set ───────────────────────────────────────────────────────────────────


def test_the_committed_set_covers_what_the_plan_asks(committed):
    entries = committed.entries
    assert len(entries) >= 40
    assert {e.kind for e in entries} == set(rset.KINDS)  # near-duplicates, traps, none
    assert {b for e in entries for b in e.benchmark} == {
        d["id"] for d in kb.BENCHMARK_DOCS
    }
    assert {c for e in entries for c in e.compliance} == {
        d["id"] for d in kb.COMPLIANCE_DOCS
    }
    assert any(e.industry is None for e in entries)
    # Every industry the 93 recorded cases ask about is labelled
    recorded = {
        call["args"]["industry"]
        for path in (EVAL / "snapshots").glob("*.json")
        for call in json.loads(path.read_text())["calls"]
        if call["method"] == "rag_context"
    }
    assert recorded <= {e.industry for e in entries}
    assert rset.shared_query_count(entries) == {
        kb.BENCHMARKS: 5 * len(entries),
        kb.COMPLIANCE: 3 * len(entries),
    }
    assert len(committed.queries) >= 5


def test_the_agents_are_the_pipelines():
    from app.orchestrator import pipeline

    assert rset.AGENTS == tuple(pipeline.AGENTS)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda r: r.update(version=2), "version 2, expected 1"),
        (
            lambda r: group(r, "it").update(benchmark=["bench_saas"]),
            "group it: benchmark ['bench_saas'] is not one known id or none",
        ),
        (
            lambda r: group(r, "it").update(
                benchmark=["bench_it_services", "bench_manufacturing"]
            ),
            "is not one known id or none",
        ),
        (
            lambda r: group(r, "healthcare").update(compliance=["comp_it_services"]),
            "must be known ids with comp_universal",
        ),
        (
            lambda r: group(r, "logistics")["industries"].append(
                {"industry": " software ", "kind": "variant"}
            ),
            "' software ' is in groups it and logistics",
        ),
        (
            lambda r: group(r, "it")["industries"].append(
                {"industry": "Mainframes", "kind": "none"}
            ),
            "kind 'none' means no benchmark",
        ),
        (
            lambda r: group(r, "it")["industries"].append(
                {"industry": "Mainframes", "kind": "legacy"}
            ),
            "kind 'legacy' is not one of",
        ),
        (lambda r: group(r, "it").pop("why"), "group it: no 'why'"),
        (
            lambda r: r.update(
                groups=[g for g in r["groups"] if g["group"] != "logistics"]
            ),
            "no industry is labelled with ['bench_logistics']",
        ),
        (lambda r: group(r, "it")["industries"].clear(), "the set needs at least 40"),
        (
            lambda r: r["tenancy"]["queries"][0]["allowed"].append(
                "past-globex-globex"
            ),
            "tenant-01: past-globex-globex may not be allowed",
        ),
        (
            lambda r: r["tenancy"]["queries"][1]["allowed"].append("past-acme-initech"),
            "tenant-02: past-acme-initech may not be allowed",
        ),
        (
            lambda r: r["tenancy"]["queries"][0].update(org="initech"),
            "tenant-01: unknown org 'initech'",
        ),
        (
            lambda r: r["tenancy"]["queries"][0].update(domain="legal"),
            "or agent 'legal'",
        ),
        (
            lambda r: r["tenancy"]["orgs"].update(acme="not-a-uuid"),
            "tenancy.orgs: org_id is not a uuid",
        ),
        (
            lambda r: r["tenancy"]["evaluations"].append(
                r["tenancy"]["evaluations"][0]
            ),
            "evaluation past-acme-initech is listed twice",
        ),
        (lambda r: r["tenancy"].pop("queries"), "missing or malformed 'queries'"),
    ],
)
def test_a_malformed_set_is_refused_with_the_reason(tmp_path, change, message):
    with pytest.raises(rset.SetError) as e:
        rset.load(write(tmp_path, change))
    assert message in str(e.value)


def test_an_unreadable_set_is_refused(tmp_path):
    path = tmp_path / "set.json"
    path.write_text("{", encoding="utf-8")
    with pytest.raises(rset.SetError):
        rset.load(path)
    with pytest.raises(rset.SetError):
        rset.load(tmp_path / "missing.json")


# ── Past evaluations in the production format ─────────────────────────────────


def test_evaluation_entry_is_what_production_stores(db_url, monkeypatch):
    result = {
        "vendor_name": "Initech",
        "recommendation": "REVIEW",
        "composite_score": 70,
        "risk_score": 60,
        "fit_score": 65,
        "confidence": 0.8,
        "agent_scores": {"financial": 72},
        "red_flags": ["late filings"],
        "final_explanation": "x" * 500,
    }
    org = kb.require_org(ORG)
    document, metadata = kb.evaluation_entry(result, org)
    assert document.splitlines()[:4] == [
        "Vendor: Initech",
        "Recommendation: REVIEW",
        "Composite Score: 70/100",
        "Risk Score: 60/100",
    ]
    assert "Confidence: 80%" in document
    assert "Agent Scores: Financial=72,\nCompliance=N/A," in document
    assert "Red Flags: late filings" in document
    assert document.endswith("Summary: " + "x" * 400)
    assert metadata == {
        "org_id": org,
        "vendor_name": "Initech",
        "recommendation": "REVIEW",
        "composite_score": 70.0,
        "risk_score": 60.0,
        "fit_score": 65.0,
        "red_flag_count": 1,
    }
    eval_id = f"entry-{uuid.uuid4().hex}"
    engine, sessions = asyncio.run(make_sessionmaker(db_url))
    store = use_rag_store(monkeypatch, sessions, seed=False)
    asyncio.run(rag_service.store_evaluation(eval_id, result, org_id=ORG))
    [stored] = asyncio.run(store.evaluations.query("Initech", 1, {"org_id": ORG}))
    asyncio.run(engine.dispose())
    assert (stored.id, stored.document, stored.metadata) == (
        eval_id,
        document,
        metadata,
    )


# ── Running it ────────────────────────────────────────────────────────────────


def test_every_query_is_answered_and_labelled(body, committed):
    shared = body["shared"]
    counts = rset.shared_query_count(committed.entries)
    for coll, n in counts.items():
        rows = [r for r in shared if r["collection"] == coll]
        assert len(rows) == n
        size = len(kb.BENCHMARK_DOCS if coll == kb.BENCHMARKS else kb.COMPLIANCE_DOCS)
        assert all(len(r["ranked"]) == size and not r["error"] for r in rows)
        assert all(r["used"] == r["ranked"][:1] for r in rows)
    assert body["summary"]["errors"] == []
    s = body["summary"][kb.BENCHMARKS]["all"]
    assert s["labelled"] + s["unlabelled"] == counts[kb.BENCHMARKS]


def test_every_tenant_query_returns_only_its_own_orgs_allowed_evaluations(body):
    t = body["summary"]["tenancy"]
    assert t["ok"] == t["queries"] == len(RAW["tenancy"]["queries"])
    assert t["other_org_returned"] == t["not_allowed_used"] == t["errors"] == []
    assert not rset.failed(body)
    rows = {r["id"]: r for r in body["tenancy"]}
    assert rows["tenant-06"]["ranked"] == []  # no evaluations: nothing asked
    assert rows["tenant-02"]["used"] == ["past-acme-hooli", "past-acme-umbrella"]


def test_a_tenant_filter_that_lets_other_orgs_through_fails_the_run(
    committed, monkeypatch
):
    """The check itself works: without the org filter, leaks are caught."""
    monkeypatch.setattr(kb, "org_filter", lambda org: {})  # no filter at all
    leaky = rset.run(dataclasses.replace(committed, entries=committed.entries[:1]))
    t = leaky["summary"]["tenancy"]
    assert {"tenant-01", "tenant-05", "tenant-07"} <= set(t["other_org_returned"])
    assert t["not_allowed_used"]  # and some reached the prompt
    assert rset.failed(leaky)
    assert "FAIL, another org's evaluation returned: tenant-01" in rset.render(leaky)


def test_an_evaluation_the_label_does_not_allow_fails_the_run(committed):
    q = dataclasses.replace(committed.queries[0], allowed=())
    strict = dataclasses.replace(committed, entries=committed.entries[:1], queries=(q,))
    got = rset.run(strict)
    assert got["summary"]["tenancy"]["not_allowed_used"] == [q.id]
    assert rset.failed(got)


def test_the_prompt_counts_follow_the_labels():
    rows = [
        {
            "relevant": ["a"],
            "used": ["a"],
            "collection": kb.BENCHMARKS,
            "group": "g",
            "kind": "variant",
        },
        {
            "relevant": ["a"],
            "used": ["b"],
            "collection": kb.BENCHMARKS,
            "group": "g",
            "kind": "variant",
        },
        {
            "relevant": [],
            "used": ["b"],
            "collection": kb.BENCHMARKS,
            "group": "n",
            "kind": "none",
        },
        {
            "relevant": ["u", "i"],
            "used": ["u"],
            "collection": kb.COMPLIANCE,
            "group": "g",
            "kind": "variant",
        },
        {
            "relevant": ["u", "i"],
            "used": ["x"],
            "collection": kb.COMPLIANCE,
            "group": "g",
            "kind": "variant",
        },
    ]
    for r in rows:
        r.update(error="", industry="X", agent="financial")
    s = rset.summary(rows, [])
    bench, comp = s[kb.BENCHMARKS]["all"], s[kb.COMPLIANCE]["all"]
    assert (bench["prompt_right"], bench["labelled"]) == (1, 2)
    assert (bench["no_label_but_used"], bench["unlabelled"]) == (1, 1)
    assert comp["prompt_recall"] == 0.25  # (1/2 + 0/2) / 2
    assert s[kb.BENCHMARKS]["by_kind"]["none"]["unlabelled"] == 1


def test_two_runs_give_the_same_numbers(body, committed):
    assert rset.run(committed) == body


def test_the_cli_writes_the_run_and_its_report(tmp_path, capsys):
    assert rset.main(["--out", str(tmp_path)]) == 0
    written = json.loads((tmp_path / "retrieval_set.json").read_text())
    assert written["set"]["industries"] == len(raw_industries())
    report = (tmp_path / "retrieval_set.md").read_text()
    assert report.startswith("## Retrieval test set")
    assert "Tenancy: 7 of 7 queries return only what they may." in report
    assert report in capsys.readouterr().out


def test_the_cli_refuses_a_malformed_set(tmp_path, capsys):
    path = write(tmp_path, lambda r: r.update(version=0))
    assert rset.main(["--set", str(path), "--out", str(tmp_path / "out")]) == 2
    assert "version 0" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def raw_industries():
    return [i for g in RAW["groups"] for i in g["industries"]]
