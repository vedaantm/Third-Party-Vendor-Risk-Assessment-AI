"""
RAG metrics (ADR 0038): tests/eval/rag_metrics.py, the eval dependency
group, and RAGAS's analytics switched off. No model is called: the judge
and embeddings here are fakes, and agents are faked where they would run.
"""

import asyncio
import importlib.util
import json
import math
import os
import random
import re
import subprocess
import sys
from pathlib import Path

import pytest
from test_eval_harness import fake_agents

from app.services import knowledge_base as kb

BACKEND = Path(__file__).resolve().parents[1]
EVAL = BACKEND / "tests" / "eval"


def _load(name):
    if f"eval_{name}" in sys.modules:
        return sys.modules[f"eval_{name}"]
    spec = importlib.util.spec_from_file_location(f"eval_{name}", EVAL / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


rm = _load("rag_metrics")  # sets RAGAS_DO_NOT_TRACK before ragas is imported
rset = _load("retrieval_set")
harness = _load("harness")


def run(coro):
    return asyncio.run(coro)


# ── Retrieval metrics ─────────────────────────────────────────────────────────


def test_the_metrics_on_hand_worked_rankings():
    ranked = ["a", "b", "c", "d"]
    assert rm.precision_at(ranked, ["b"], 1) == 0.0
    assert rm.precision_at(ranked, ["a", "c"], 3) == pytest.approx(2 / 3)
    assert rm.recall_at(ranked, ["a", "c"], 1) == 0.5
    assert rm.recall_at(ranked, ["a", "c"], 3) == 1.0
    assert rm.hit_at(ranked, ["c"], 2) == 0.0
    assert rm.hit_at(ranked, ["c"], 3) == 1.0
    assert rm.reciprocal_rank(ranked, ["c", "d"]) == pytest.approx(1 / 3)
    assert rm.reciprocal_rank(ranked, ["z"]) == 0.0
    # Not applicable: nothing retrieved, or nothing labelled
    assert rm.precision_at([], ["a"], 1) is None
    assert rm.recall_at(ranked, [], 1) is None
    assert rm.hit_at(ranked, [], 1) is None
    assert rm.reciprocal_rank(ranked, []) is None


def test_precision_and_recall_match_ragas_id_based_metrics():
    """Same definitions as RAGAS's IDBasedContextPrecision and Recall."""
    from ragas.dataset_schema import SingleTurnSample
    from ragas.metrics._context_precision import IDBasedContextPrecision
    from ragas.metrics._context_recall import IDBasedContextRecall

    chunks = [d["id"] for d in kb.BENCHMARK_DOCS]
    rng = random.Random(7)
    precision, recall = IDBasedContextPrecision(), IDBasedContextRecall()

    def ragas(metric, retrieved, reference):
        sample = SingleTurnSample(
            retrieved_context_ids=retrieved, reference_context_ids=reference
        )
        value = run(metric._single_turn_ascore(sample, callbacks=None))
        return None if math.isnan(value) else value

    for _ in range(60):
        ranked = rng.sample(chunks, len(chunks))
        relevant = rng.sample(chunks, rng.randint(0, 2))
        for k in (1, 3, 5):
            assert rm.precision_at(ranked, relevant, k) == ragas(
                precision, ranked[:k], relevant
            )
            assert rm.recall_at(ranked, relevant, k) == ragas(
                recall, ranked[:k], relevant
            )


@pytest.fixture(scope="module")
def retrieval_body():
    return rset.run(rset.load())


def test_k1_scores_agree_with_the_test_sets_prompt_counts(retrieval_body):
    """hit@1 and recall@1 are what reached the prompt: the item-2 counts."""
    scores = rm.score_retrieval(retrieval_body)
    counts = retrieval_body["summary"]
    for coll in (kb.BENCHMARKS, kb.COMPLIANCE):
        got, plain = scores[coll]["all"], counts[coll]["all"]
        assert got["labelled"] == plain["labelled"]
        assert got["recall@1"] == plain["prompt_recall"]
    bench = counts[kb.BENCHMARKS]["all"]
    assert scores[kb.BENCHMARKS]["all"]["hit@1"] == round(
        bench["prompt_right"] / bench["labelled"], 4
    )
    assert scores[kb.BENCHMARKS]["all"]["returned_when_none@1"] == round(
        bench["no_label_but_used"] / bench["unlabelled"], 4
    )
    # Every benchmark is ranked, so the right one is always somewhere in 5
    assert scores[kb.BENCHMARKS]["all"]["recall@5"] == 1.0


def test_two_scorings_are_identical_and_render(retrieval_body):
    first = rm.score_retrieval(retrieval_body)
    assert rm.score_retrieval(rset.run(rset.load())) == first
    report = rm.render_retrieval(first)
    assert "### Benchmarks" in report and "### Compliance requirements" in report
    assert "| P@5 |" not in report.split("### Compliance")[1]  # only 3 texts
    assert "Labelled none (55 queries)" in report


def test_the_cli_writes_scores_and_report(tmp_path, capsys):
    assert rm.main(["retrieval", "--out", str(tmp_path)]) == 0
    scores = json.loads((tmp_path / "retrieval_metrics.json").read_text())
    assert set(scores) == {kb.BENCHMARKS, kb.COMPLIANCE}
    assert (tmp_path / "retrieval_metrics.md").read_text() in capsys.readouterr().out


# ── RAGAS analytics ───────────────────────────────────────────────────────────


def test_ragas_analytics_are_off_and_send_nothing(monkeypatch):
    import requests
    from ragas import _analytics

    sent = []
    monkeypatch.setattr(requests, "post", lambda *a, **kw: sent.append(a))
    _analytics.do_not_track.cache_clear()
    assert _analytics.do_not_track() is True
    _analytics.track(_analytics.IsCompleteEvent(event_type="x"))
    _analytics._analytics_batcher.flush()
    assert sent == []


def test_importing_the_metrics_switches_analytics_off_in_a_fresh_process():
    env = {k: v for k, v in os.environ.items() if k != "RAGAS_DO_NOT_TRACK"}
    code = (
        "import runpy; runpy.run_path('tests/eval/rag_metrics.py', run_name='x'); "
        "from ragas import _analytics; print(_analytics.do_not_track())"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=BACKEND,
        env={**env, "GROQ_API_KEY": "x", "DATABASE_URL": "sqlite+aiosqlite://"},
        check=False,
        timeout=300,
    )
    assert out.stdout.strip().splitlines()[-1] == "True", out.stderr[-2000:]


# ── Generation metrics ────────────────────────────────────────────────────────


def _judge():
    from ragas.embeddings.base import BaseRagasEmbedding
    from ragas.llms.base import InstructorBaseRagasLLM

    class Judge(InstructorBaseRagasLLM):
        """Two statements; the first supported, the second not."""

        def __init__(self):
            self.prompts = []

        def generate(self, prompt, response_model):
            self.prompts.append(prompt)
            name = response_model.__name__
            if name == "StatementGeneratorOutput":
                return response_model(statements=["D/E is 3.6.", "Revenue doubled."])
            if name == "NLIStatementOutput":
                return response_model(
                    statements=[
                        {"statement": "D/E is 3.6.", "reason": "in data", "verdict": 1},
                        {
                            "statement": "Revenue doubled.",
                            "reason": "absent",
                            "verdict": 0,
                        },
                    ]
                )
            if name == "AnswerRelevanceOutput":
                return response_model(
                    question="What is the financial risk?", noncommittal=0
                )
            raise AssertionError(name)

        async def agenerate(self, prompt, response_model):
            return self.generate(prompt, response_model)

    class Embeddings(BaseRagasEmbedding):
        def embed_text(self, text, **kw):
            return [1.0, 0.0, 1.0]

        async def aembed_text(self, text, **kw):
            return self.embed_text(text)

    return Judge(), Embeddings()


SAMPLE = {
    "case_id": "case-x",
    "agent": "financial",
    "user_input": "What is the financial risk of Okta, and what in the data supports it?",
    "response": "D/E is 3.6. Revenue doubled.",
    "retrieved_contexts": ["debt_to_equity: 3.6"],
}


def test_generation_scores_come_from_ragas_with_the_judge_given():
    judge, embeddings = _judge()
    [row] = run(rm.score_generation([SAMPLE], judge, embeddings))
    assert row["faithfulness"] == 0.5  # one of two statements supported
    assert row["answer_relevancy"] == 1.0  # same embedding as the question
    assert row["error"] == ""
    assert any(
        "debt_to_equity: 3.6" in p for p in judge.prompts
    )  # the context it was given


def test_a_sample_without_an_answer_or_with_a_failing_judge_is_reported():
    judge, embeddings = _judge()

    def broken(prompt, response_model):
        raise RuntimeError("judge unavailable")

    rows = run(rm.score_generation([{**SAMPLE, "response": ""}], judge, embeddings))
    assert rows[0]["error"] == "no answer" and rows[0]["faithfulness"] is None
    judge.generate = broken
    [row] = run(rm.score_generation([SAMPLE], judge, embeddings))
    assert row["faithfulness"] is None and "judge unavailable" in row["error"]
    s = rm.summarise_generation([row, {**row, "faithfulness": 0.5, "error": ""}])
    assert s["all"] == {
        "samples": 2,
        "faithfulness": 0.5,
        "answer_relevancy": None,
        "errors": 1,
    }


def test_samples_give_each_agent_its_answer_and_its_exact_request(tmp_path):
    """From a real replay of a recorded case, answered by the committed cache."""
    cases = harness.load_cases()
    record = run(
        harness.replay(
            cases["case-006"], cache=harness.ResponseCache(harness.LLM_CACHE, "only")
        )
    )
    rows = rm.samples(record, cases["case-006"])
    assert [r["agent"] for r in rows] == list(harness.pipeline.AGENTS)
    for r in rows:
        assert r["response"]
        assert r["user_input"] == rm.QUESTION.format(
            agent=r["agent"], vendor="Microsoft"
        )
        [context] = r["retrieved_contexts"]
        assert "Microsoft" in context
    assert "KNOWLEDGE BASE CONTEXT" in rows[0]["retrieved_contexts"][0]


# ── Noise sensitivity ─────────────────────────────────────────────────────────


def test_noise_goes_inside_the_knowledge_base_block():
    block = (
        "\n\n"
        + rm.RULE
        + "\nKNOWLEDGE BASE CONTEXT (use as benchmarks):\n"
        + rm.RULE
        + "\nA\n"
        + rm.RULE
    )
    got = rm.with_noise(block, "NOISE")
    assert got.endswith("\nA\n\nNOISE\n" + rm.RULE)
    assert rm.with_noise("", "NOISE").endswith(rm.RULE + "\nNOISE\n" + rm.RULE)
    with pytest.raises(ValueError):
        rm.with_noise("not a block", "NOISE")


def test_the_noise_is_the_benchmark_ranked_last_under_the_vendors_header():
    retrieval = _load("retrieval")
    with retrieval.eval_store() as store:
        part = asyncio.run(rm.noise_part(store, "IT Services", "financial"))
        got = asyncio.run(
            kb.retrieve(
                store,
                "x",
                "IT Services",
                "financial",
                kb.require_org(rm.NOISE_ORG),
                rank=None,
            )
        )
    [bench] = [q for q in got.queries if q.collection == kb.BENCHMARKS]
    last = next(d["text"] for d in kb.BENCHMARK_DOCS if d["id"] == bench.hits[-1].id)
    assert part == f"INDUSTRY BENCHMARKS (IT Services):\n{last}"
    assert bench.hits[-1].id not in bench.used


def test_shift_and_its_summary():
    base = {
        "case_id": "c",
        "result": {
            "agent_scores": {"financial": 70, "compliance": None},
            "composite_score": 70,
            "recommendation": "REVIEW",
        },
    }
    noisy = {
        "case_id": "c",
        "result": {
            "agent_scores": {"financial": 62.5, "compliance": 80},
            "composite_score": 66,
            "recommendation": "REJECT",
        },
    }
    s = rm.shift(base, noisy)
    assert s["agents"]["financial"]["delta"] == -7.5
    assert s["agents"]["compliance"]["delta"] is None
    assert s["decision_changed"] and s["composite_delta"] == -4
    summary = rm.summarise_noise([s])
    assert summary == {
        "cases": 1,
        "agent_scores": 1,
        "mean_abs_delta": 7.5,
        "max_abs_delta": 7.5,
        "moved_over_5": 1,
        "decisions_changed": ["c"],
    }


def test_the_noise_run_gives_the_agents_the_extra_chunk_and_measures_the_move(
    monkeypatch,
):
    """Agents faked: the financial one scores 10 lower when it sees two benchmarks."""
    seen: dict[str, list[str]] = {}
    fake_agents(monkeypatch, seen)
    real = harness.pipeline.run_financial_agent

    async def financial(state):
        out = await real(state)
        blocks = len(
            re.findall(
                "INDUSTRY BENCHMARKS", state["financial_data"].get("rag_context", "")
            )
        )
        return {**out, "score": 80.0 - 10 * (blocks - 1)}

    monkeypatch.setattr(harness.pipeline, "run_financial_agent", financial)

    async def replay(case, cache, wrap=None):
        return await harness.replay(case, cache=cache, wrap=wrap)

    body = run(rm.noise_run(["case-006"], "only", replay=replay))
    [case] = body["cases"]
    assert case["agents"]["financial"]["delta"] == -10.0
    assert all(case["agents"][a]["delta"] == 0 for a in ("compliance", "operational"))
    assert set(body["noise"]["case-006"]) == set(harness.pipeline.AGENTS)
    assert body["summary"]["moved_over_5"] == 1
    # The base replay saw the recorded context; the noisy one one more chunk
    base_fin, noisy_fin = seen["financial"][0], seen["financial"][1]
    assert base_fin.count("INDUSTRY BENCHMARKS") + 1 == noisy_fin.count(
        "INDUSTRY BENCHMARKS"
    )


# ── The eval group stays out of production ────────────────────────────────────


def test_the_eval_group_never_reaches_the_image_or_the_runtime_audit():
    pyproject = (BACKEND / "pyproject.toml").read_text()
    assert re.search(r'^default-groups = \["dev", "eval"\]$', pyproject, re.MULTILINE)
    assert re.search(
        r'^eval = \[\n    "ragas==\d+\.\d+\.\d+",', pyproject, re.MULTILINE
    )
    dockerfile = (BACKEND / "Dockerfile").read_text()
    assert re.findall(r"uv sync[^\n]*", dockerfile) == [
        "uv sync --locked --no-default-groups"
    ]
    makefile = (BACKEND.parent / "Makefile").read_text()
    [audit] = re.findall(r"uv export[^\n]*", makefile)
    assert "--no-default-groups" in audit
    runtime = subprocess.run(
        [
            "uv",
            "export",
            "--locked",
            "--no-default-groups",
            "--no-hashes",
            "--format",
            "requirements-txt",
        ],
        capture_output=True,
        text=True,
        cwd=BACKEND,
        check=True,
        timeout=120,
    ).stdout
    names = {line.split("==")[0] for line in runtime.splitlines() if "==" in line}
    assert names.isdisjoint(
        {"ragas", "datasets", "instructor", "langchain-openai", "openai"}
    )
    assert {"fastapi", "langchain-groq", "pgvector"} <= names
