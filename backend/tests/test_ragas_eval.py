"""
make eval-rag (ADR 0042): tests/eval/ragas_eval.py, the RAG evaluation
over the committed data. No model, no key, no network.
"""

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from app.services import knowledge_base as kb

EVAL = Path(__file__).parent / "eval"


def _load(name):
    if f"eval_{name}" in sys.modules:
        return sys.modules[f"eval_{name}"]
    spec = importlib.util.spec_from_file_location(f"eval_{name}", EVAL / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


re_ = _load("ragas_eval")
harness = _load("harness")
rm = _load("rag_metrics")


@pytest.fixture(scope="module")
def body():
    return asyncio.run(re_.evaluate())


def test_the_committed_report(body):
    r = body["retrieval"]
    # Context recall is recall@1, what production puts in the prompt
    for coll in (kb.BENCHMARKS, kb.COMPLIANCE):
        assert r["context_recall"][coll] == r["scores"][coll]["all"]["recall@1"]
        assert 0 <= r["context_recall"][coll] <= 1
    # The plan's bar: no query returns another tenant's past evaluation
    assert r["tenancy"]["cross_tenant"] == []
    assert r["tenancy"]["ok"] == r["tenancy"]["queries"] > 0
    assert r["errors"] == [] and body["contexts"]["errors"] == []
    c = body["contexts"]
    assert c["reproduced"] == c["calls"] == 5 * c["cases"] and c["not_reproduced"] == []
    g = body["generation"]
    assert g["validated"] is False
    assert g["not_replayed"] == [] and g["not_judged"] == []
    assert g["summary"]["all"]["samples"] == 5 * len(re_.GENERATION_CASES)
    assert re_.failed(body) == []
    report = re_.render(body)
    assert "**Cross-tenant results: 0**" in report
    assert "not validated" in report


def test_two_runs_write_byte_identical_json(tmp_path, monkeypatch):
    """The plan's bar for make eval-rag: the same numbers on two replays."""
    every = harness.load_cases()
    few = {k: every[k] for k in ("case-006", "case-033", "case-001")}
    monkeypatch.setattr(harness, "load_cases", lambda *a, **k: few)
    for i in (1, 2):
        assert re_.main(["--out", str(tmp_path / str(i))]) == 0
    one = (tmp_path / "1" / "rag.json").read_bytes()
    assert one == (tmp_path / "2" / "rag.json").read_bytes()
    text = one.decode()
    assert str(tmp_path) not in text and "2026-" not in text  # no path, no time


def test_a_leak_or_a_failed_query_fails_the_command(body):
    leaked = json.loads(json.dumps(body))
    leaked["retrieval"]["tenancy"]["cross_tenant"] = ["tenant-03"]
    leaked["contexts"]["errors"] = ["case-001 financial benchmarks: boom"]
    problems = re_.failed(leaked)
    assert problems == [
        "tenant query tenant-03 returned a past evaluation it must not see",
        "retrieval failed: case-001 financial benchmarks: boom",
    ]
    report = re_.render(leaked)
    assert "**Cross-tenant results: 1**" in report and "**Failed:**" in report


def test_a_changed_context_is_reported_not_failed(body):
    changed = json.loads(json.dumps(body))
    changed["contexts"]["not_reproduced"] = ["case-001 financial"]
    changed["contexts"]["reproduced"] -= 1
    assert re_.failed(changed) == []
    assert "must be recorded again (`make eval-smoke`)" in re_.render(changed)


def test_generation_that_no_longer_replays_is_not_measured(tmp_path, monkeypatch):
    monkeypatch.setattr(harness, "LLM_CACHE", tmp_path / "empty")
    g = asyncio.run(re_.generation_part(("case-006",)))
    assert g["not_replayed"] == ["case-006"]
    assert g["summary"]["all"]["samples"] == 0
    body = {
        "retrieval": {
            "context_recall": {},
            "scores": {c: {"all": rm.score_rows([])} for c in re_.COLLECTIONS},
            "tenancy": {"queries": 0, "ok": 0, "cross_tenant": [], "errors": []},
            "errors": [],
        },
        "contexts": {
            "cases": 0,
            "calls": 0,
            "reproduced": 0,
            "not_reproduced": [],
            "errors": [],
        },
        "generation": g,
    }
    assert "Not measured: 1 cases no longer replay" in re_.render(body)


def test_the_scaffold_is_gone():
    source = (EVAL / "ragas_eval.py").read_text()
    for word in ("mock", "demo", "from ragas import evaluate", "datasets", "supabase"):
        assert word not in source.lower().replace("ragas_eval", ""), word
    assert not (EVAL / "run_eval.py").exists()  # it read the production database
