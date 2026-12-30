"""
The RAG gate (tests/eval/rag_gate.py, ADR 0043): the comparison, its
gates and the report on hand-built evaluations, and the base side in a
throwaway git repository with the base's scripts faked. The real
evaluation's own tests are in test_ragas_eval.py.
"""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from app.services import knowledge_base as kb

EVAL_DIR = Path(__file__).resolve().parent / "eval"


def _load(name):
    if f"eval_{name}" in sys.modules:
        return sys.modules[f"eval_{name}"]
    spec = importlib.util.spec_from_file_location(
        f"eval_{name}", EVAL_DIR / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


gate = _load("rag_gate")
smoke = _load("smoke")

B, C = kb.BENCHMARKS, kb.COMPLIANCE


def row(coll, industry, agent="financial", *, relevant=("x",), top="x"):
    """One labelled-set row: the chunk ranked first is `top`."""
    return {
        "collection": coll,
        "industry": industry,
        "agent": agent,
        "relevant": list(relevant),
        "ranked": [top, "other"],
    }


def rows(coll, hits, n=20):
    """n queries of a collection, the first `hits` of them answered right."""
    return [row(coll, f"ind-{i}", top="x" if i < hits else "wrong") for i in range(n)]


def body(*, cross=(), tenant_errors=(), errors=(), queries=7, reproduced=465):
    return {
        "retrieval": {
            "tenancy": {
                "queries": queries,
                "ok": queries - len(cross) - len(tenant_errors),
                "cross_tenant": list(cross),
                "errors": list(tenant_errors),
            },
            "errors": list(errors),
        },
        "contexts": {
            "cases": 93,
            "calls": 465,
            "reproduced": reproduced,
            "not_reproduced": [{"case_id": "c"}] * (465 - reproduced),
            "errors": [],
        },
        "generation": {
            "summary": {
                "all": {"faithfulness": 0.61, "answer_relevancy": 0.7, "samples": 10}
            }
        },
    }


def side(bench_hits=13, comp_hits=12, **kw):
    return gate.Side(body(**kw), rows(B, bench_hits) + rows(C, comp_hits))


# ─── The comparison ───────────────────────────────────────────────────────────


def test_the_same_retrieval_passes_every_gate():
    failures, deltas = gate.compare(side(), side())
    assert failures == {g: [] for g in gate.GATES}
    assert deltas["retrieval"][B]["head"]["recall@1"] == 0.65
    assert deltas["retrieval"][B]["base"]["recall@1"] == 0.65


def test_a_drop_of_exactly_five_points_passes_and_more_fails():
    # 0.65 - 0.60 is 0.05000000000000004 in floating point: still allowed
    failures, _ = gate.compare(side(bench_hits=12), side(bench_hits=13))
    assert failures["context recall"] == []
    failures, _ = gate.compare(side(bench_hits=11), side(bench_hits=13))
    assert failures["context recall"] == [
        (
            "Benchmarks: context recall 0.55, 10.0 points below the base's 0.65 "
            "(the gate allows 5)"
        )
    ]


def test_each_collection_is_gated_on_its_own():
    # A gain in one collection does not pay for a loss in the other
    failures, _ = gate.compare(
        side(bench_hits=20, comp_hits=10), side(bench_hits=13, comp_hits=12)
    )
    assert len(failures["context recall"]) == 1
    assert failures["context recall"][0].startswith("Compliance requirements:")


def test_both_sides_are_scored_with_the_heads_labels():
    # The base's labels were wrong ("y"); its ranking was right by the head's
    head = gate.Side(body(), [row(B, "a"), row(C, "a")])
    base = gate.Side(
        body(), [row(B, "a", relevant=("y",)), row(C, "a", relevant=("y",))]
    )
    failures, deltas = gate.compare(head, base)
    assert deltas["retrieval"][B]["base"]["recall@1"] == 1.0
    assert failures["context recall"] == []


def test_a_relabel_alone_does_not_fail_the_gate():
    # Same rankings; the head moves a label to the chunk both rank second.
    # Both sides are then scored by the new label: no delta, whatever the old one
    relabel = [row(B, f"ind-{i}", relevant=("other",)) for i in range(20)]
    head = gate.Side(body(), relabel + rows(C, 12))
    failures, deltas = gate.compare(head, side())
    p = deltas["retrieval"][B]
    assert p["head"]["recall@1"] == p["base"]["recall@1"] == 0.0
    assert failures["context recall"] == []


def test_queries_the_base_does_not_ask_are_new_not_compared():
    head = gate.Side(body(), rows(B, 13) + [row(B, "new", top="wrong")] + rows(C, 12))
    _, deltas = gate.compare(head, side())
    p = deltas["retrieval"][B]
    assert (p["compared"], p["labelled"]) == (20, 21)
    assert p["head"]["recall@1"] == 0.65  # the new query is not in the delta


def test_queries_labelled_none_are_not_in_context_recall():
    head = gate.Side(body(), [*rows(B, 13), row(B, "none", relevant=()), *rows(C, 12)])
    _, deltas = gate.compare(head, side())
    assert deltas["retrieval"][B]["labelled"] == 20


def test_nothing_to_compare_fails_rather_than_passes():
    head = gate.Side(body(), rows(B, 13) + [row(C, "only-head")])
    failures, _ = gate.compare(head, side())
    assert failures["context recall"] == [
        (
            "Compliance requirements: no labelled query is asked by both sides, "
            "so context recall cannot be compared"
        )
    ]


def test_a_query_asked_twice_is_an_error():
    twice = gate.Side(body(), [row(B, "a"), row(B, "a")])
    with pytest.raises(gate.GateError, match="asks"):
        gate.compare(twice, side())


def test_a_leak_fails_whatever_the_base_did():
    # The base leaked too: absolute, not a delta
    failures, _ = gate.compare(side(cross=["t3"]), side(cross=["t3"]))
    assert failures["cross-tenant"] == [
        "tenant query t3 returned a past evaluation it must not see"
    ]
    assert failures["context recall"] == []


def test_a_tenant_query_that_cannot_run_fails():
    failures, _ = gate.compare(side(tenant_errors=["t1"]), side())
    assert failures["cross-tenant"] == [
        "tenant query t1 could not run, so it proves nothing"
    ]


def test_a_failed_retrieval_query_fails():
    failures, _ = gate.compare(side(errors=["benchmarks: boom"]), side())
    assert failures["retrieval"] == ["retrieval failed: benchmarks: boom"]


# ─── The report ───────────────────────────────────────────────────────────────


def _report(head, base):
    failures, deltas = gate.compare(head, base)
    return gate.render("0123456789abcdef", failures, deltas)


def test_the_report_shows_base_to_head_with_the_delta():
    text = _report(side(bench_hits=11), side())
    assert text.startswith("## RAG gate\n")
    assert "(`0123456`)" in text
    assert "| Benchmarks | 20 | **0.65 → 0.55 (−0.10)** |" in text
    assert "| Compliance requirements | 20 | **0.60 → 0.60 (±0.00)** |" in text
    assert (
        "| Context recall | more than 5 points below the base, per collection | **fail** |"
        in text
    )
    assert "| Cross-tenant |" in text and text.count("| pass |") == 2
    assert "**Failed:**\n- Benchmarks: context recall 0.55" in text
    assert (
        "**Cross-tenant results: 0** (7 of 7 tenant queries as allowed; base: 7 of 7)."
        in text
    )


def test_the_report_counts_new_queries_and_warns_of_a_weaker_tenant_check():
    head = gate.Side(body(queries=6), rows(B, 13) + [row(B, "new")] + rows(C, 12))
    text = _report(head, side())
    assert "| Benchmarks | 20 (+1 new) |" in text
    assert "fewer queries than the base (6 against 7)" in text
    assert "Failed" not in text


def test_the_report_says_which_agents_must_be_recorded_again():
    text = _report(side(reproduced=460), side())
    assert "460 of 465 agent retrievals reproduce (base: 465 of 465)" in text
    assert "5 agents would now get a different context" in text
    assert "make eval-smoke" in text


def test_the_report_says_ragas_does_not_see_a_retrieval_change():
    text = _report(side(), side())
    assert "RAGAS (not validated, never gated)" in text
    assert "a retrieval change does not move them" in text


# ─── The base side ────────────────────────────────────────────────────────────


def _git(cwd, *args):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A git repo whose base commit has the two eval scripts."""
    root = tmp_path / "repo"
    ev = root / "backend" / "tests" / "eval"
    ev.mkdir(parents=True)
    for script in ("ragas_eval.py", "retrieval_set.py"):
        (ev / script).write_text("# the base's own\n")
    _git(tmp_path, "init", "-q", str(root))
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "base")
    monkeypatch.setattr(smoke, "REPO_DIR", root)
    return root


def _fake_uv(monkeypatch, seen, *, code=0, write=True):
    real_run = subprocess.run

    def run(cmd, **kw):
        if cmd[0] != "uv":
            return real_run(cmd, **kw)
        seen.append({"cmd": cmd, "cwd": Path(kw["cwd"]), "env": kw["env"]})
        out = Path(cmd[cmd.index("--out") + 1])
        out.mkdir(parents=True, exist_ok=True)
        if write and cmd[5].endswith("ragas_eval.py"):
            (out / "rag.json").write_text(json.dumps(body()))
        if write and cmd[5].endswith("retrieval_set.py"):
            (out / "retrieval_set.json").write_text(json.dumps({"shared": rows(B, 13)}))
        return subprocess.CompletedProcess(cmd, code, "", "Traceback: boom")

    monkeypatch.setattr(gate.subprocess, "run", run)


def test_the_base_runs_its_own_scripts_in_a_worktree_that_is_removed(
    repo, monkeypatch, tmp_path
):
    seen: list[dict] = []
    _fake_uv(monkeypatch, seen, code=1)  # 1 is the base's verdict, not a crash
    base = gate.base_side("HEAD", tmp_path / "out")

    assert base.body == body()
    assert base.rows == rows(B, 13)
    assert [s["cmd"][5] for s in seen] == [
        "tests/eval/ragas_eval.py",
        "tests/eval/retrieval_set.py",
    ]
    for s in seen:
        assert s["cmd"][:5] == ["uv", "run", "--locked", "--quiet", "python"]
        assert s["cwd"].name == "backend" and s["cwd"] != repo / "backend"
        assert not s["cwd"].exists()  # the worktree is removed
        assert s["env"]["GROQ_API_KEY"]  # settings load without a real key
        assert "VIRTUAL_ENV" not in s["env"]  # the base's own environment
    worktrees = subprocess.run(
        ["git", "worktree", "list"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert len(worktrees.strip().splitlines()) == 1


def test_a_base_script_that_crashes_is_an_error(repo, monkeypatch, tmp_path):
    seen: list[dict] = []
    _fake_uv(monkeypatch, seen, code=2)
    with pytest.raises(gate.GateError, match=r"ragas_eval.py failed \(exit 2\)"):
        gate.base_side("HEAD", tmp_path / "out")


def test_a_base_script_that_writes_nothing_is_an_error(repo, monkeypatch, tmp_path):
    seen: list[dict] = []
    _fake_uv(monkeypatch, seen, write=False)
    with pytest.raises(gate.GateError, match=r"exit 0"):
        gate.base_side("HEAD", tmp_path / "out")


def test_a_base_without_the_evaluation_says_to_rebase(repo, monkeypatch, tmp_path):
    (repo / "backend" / "tests" / "eval" / "ragas_eval.py").unlink()
    _git(repo, "commit", "-q", "-am", "older")
    with pytest.raises(gate.GateError, match="rebase on main"):
        gate.base_side("HEAD", tmp_path / "out")


def test_an_unknown_base_is_an_error(repo, tmp_path):
    with pytest.raises(gate.GateError, match="rev-parse"):
        gate.base_side("no-such-ref", tmp_path / "out")


# ─── CLI ──────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("failures", "code"),
    [
        ({g: [] for g in gate.GATES}, 0),
        ({**{key: [] for key in gate.GATES}, "cross-tenant": ["leak"]}, 1),
    ],
)
def test_main_writes_the_report_and_exits_on_the_verdict(
    monkeypatch, tmp_path, failures, code
):
    monkeypatch.setattr(
        gate, "gate", lambda ref, out: gate.Outcome("## RAG gate\n", failures, {"d": 1})
    )
    report, js = tmp_path / "r.md", tmp_path / "r.json"
    assert (
        gate.main(["--base", "x", "--report", str(report), "--json", str(js)]) == code
    )
    assert report.read_text() == "## RAG gate\n"
    assert json.loads(js.read_text()) == {"failures": failures, "deltas": {"d": 1}}


def test_main_exits_2_when_the_comparison_cannot_run(monkeypatch, capsys):
    def boom(ref, out):
        raise gate.GateError("the base's ragas_eval.py failed")

    monkeypatch.setattr(gate, "gate", boom)
    assert gate.main(["--base", "x"]) == 2
    assert "error: the base's ragas_eval.py failed" in capsys.readouterr().err
