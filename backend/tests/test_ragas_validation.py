"""
RAGAS faithfulness against the labels and the Phase 2 judge (ADR 0040):
tests/eval/ragas_validation.py.

The logic runs on small made-up examples with a judge that answers from a
table; one test goes through the real Groq client and the response cache,
against a fake server. No model is called and the committed cache is never
written.
"""

import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest

EVAL = Path(__file__).parent / "eval"


def _load(name):
    if f"eval_{name}" in sys.modules:
        return sys.modules[f"eval_{name}"]
    spec = importlib.util.spec_from_file_location(f"eval_{name}", EVAL / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


rv = _load("ragas_validation")
rj = _load("ragas_judge")
rm = _load("rag_metrics")
faith = _load("faithfulness")

S, U, C = faith.SUPPORTED, faith.UNSUPPORTED, faith.CONTRADICTED


def run(coro):
    return asyncio.run(coro)


def make_examples(labels_by_example: list[list[str]]):
    """Examples whose statements carry the given labels, and the labels table."""
    examples, labels = [], {}
    for i, row in enumerate(labels_by_example, 1):
        ex_id = f"case-{i:03d}/financial"
        examples.append(
            {
                "id": ex_id,
                "agent": "financial",
                "vendor_name": f"Vendor {i}",
                "context": f"CONTEXT-{i}: revenue grew; debt is low.",
                "statements": [
                    {"n": n, "field": "reasoning", "text": f"claim {i}.{n}"}
                    for n in range(1, len(row) + 1)
                ],
            }
        )
        for n, label in enumerate(row, 1):
            labels[(ex_id, n)] = label
    return examples, labels


# Supported shares 1, 3/4, 2/4, 1/4: six flagged statements
GRADED = [[S, S, S, S], [S, S, S, U], [S, S, U, C], [S, U, U, U]]


def _instructor_llm():
    from ragas.llms.base import InstructorBaseRagasLLM

    return InstructorBaseRagasLLM


class TableJudge(_instructor_llm()):
    """RAGAS's judge interface; answers each statement from verdicts[text]."""

    def __init__(
        self, verdicts: dict[str, int], fail: dict[str, Exception] | None = None
    ):
        self.verdicts = verdicts
        self.fail = fail or {}
        self.prompts: list[tuple[str, str]] = []

    def _texts(self, prompt):
        return [t for t in self.verdicts if f'"{t}"' in prompt]

    async def agenerate(self, prompt, response_model):
        from ragas.metrics.collections.faithfulness.util import (
            NLIStatementOutput,
            StatementFaithfulnessAnswer,
            StatementGeneratorOutput,
        )

        self.prompts.append((response_model.__name__, prompt))
        texts = (
            self._texts(prompt)
            if response_model is NLIStatementOutput
            else [t for t in self.verdicts if t in prompt]
        )
        for text, error in self.fail.items():
            if text in texts:
                raise error
        if response_model is StatementGeneratorOutput:
            return StatementGeneratorOutput(statements=texts)
        return NLIStatementOutput(
            statements=[
                StatementFaithfulnessAnswer(
                    statement=t, reason="r", verdict=self.verdicts[t]
                )
                for t in texts
            ]
        )

    def generate(self, prompt, response_model):
        return asyncio.run(self.agenerate(prompt, response_model))


def agreeing_judge(examples, labels):
    return TableJudge(
        {
            s["text"]: int(labels[(ex["id"], s["n"])] == S)
            for ex in examples
            for s in ex["statements"]
        }
    )


@pytest.fixture
def phase2(monkeypatch):
    """The Phase 2 judge's cached verdicts: a table, or a cache miss."""
    from app.llm.response_cache import ResponseCacheMiss

    table: dict[str, list[str]] = {}

    async def judge_examples(examples, cache_mode, ask=None):
        assert cache_mode == "only"  # never called live here
        [ex] = examples
        if ex["id"] not in table:
            raise ResponseCacheMiss("no stored answer")
        return {ex["id"]: [{"verdict": v} for v in table[ex["id"]]]}

    monkeypatch.setattr(faith, "judge_examples", judge_examples)
    return table


def validate(examples, labels, judge, labelled_by="person", **kw):
    return run(
        rv.validate(
            "use",
            labelled_by,
            judge=judge,
            secure=False,
            examples=examples,
            labels=labels,
            **kw,
        )
    )


# ── Statistics ────────────────────────────────────────────────────────────────


def test_spearman():
    assert rv.spearman([1, 2, 3, 4], [10, 20, 30, 40]) == 1.0
    assert rv.spearman([1, 2, 3, 4], [4, 3, 2, 1]) == -1.0
    # Ties share their mean rank: [1, 2.5, 2.5, 4] against [1, 2, 3, 4]
    assert rv.spearman([0.1, 0.5, 0.5, 0.9], [1, 2, 3, 4]) == pytest.approx(
        0.9487, abs=1e-4
    )
    assert rv._ranks([3.0, 1.0, 3.0]) == [2.5, 1.0, 2.5]
    assert rv.spearman([1, 1, 1], [1, 2, 3]) is None  # one side constant
    assert rv.spearman([1, 2], [1, 2]) is None  # too few pairs


def test_share_ignores_unjudged():
    assert rv.share([S, U, faith.UNJUDGED, S]) == round(2 / 3, 4)
    assert rv.share([C, S]) == 0.5  # contradicted is not supported
    assert rv.share([faith.UNJUDGED]) is None
    assert rv.compare([(1.0, 0.5), (None, 1.0), (0.5, None)]) == {
        "pairs": 1,
        "spearman": None,
        "mean_abs_diff": 0.5,
    }


# ── RAGAS's verdicts on the labelled statements ───────────────────────────────


def test_verdicts_use_ragas_own_prompt_on_exactly_the_labelled_statements():
    from ragas.metrics.collections.faithfulness.util import (
        NLIStatementInput,
        NLIStatementPrompt,
    )

    [ex], _ = make_examples([[S, U, S]])
    judge = TableJudge({"claim 1.1": 1, "claim 1.2": 0, "claim 1.3": 1})
    got = run(rv.verdicts(ex, judge))
    assert [v["verdict"] for v in got] == [S, U, S]
    [(schema, prompt)] = judge.prompts
    assert schema == "NLIStatementOutput"
    assert prompt == NLIStatementPrompt().to_string(
        NLIStatementInput(
            context=ex["context"], statements=["claim 1.1", "claim 1.2", "claim 1.3"]
        )
    )


def test_a_lost_count_leaves_every_statement_unjudged():
    [ex], _ = make_examples([[S, S, S]])
    judge = TableJudge({"claim 1.1": 1, "claim 1.2": 1})  # no verdict for 1.3
    got = run(rv.verdicts(ex, judge))
    assert [v["verdict"] for v in got] == [faith.UNJUDGED] * 3
    assert "different number" in got[0]["reason"]


# ── Validation ────────────────────────────────────────────────────────────────


def test_a_judge_that_agrees_with_a_person_is_trusted(phase2):
    examples, labels = make_examples(GRADED)
    for ex in examples:
        phase2[ex["id"]] = [labels[(ex["id"], s["n"])] for s in ex["statements"]]
    r = validate(examples, labels, agreeing_judge(examples, labels))
    s = r["statement_level"]
    assert s["ragas_judged"] == s["labelled"] == 16
    assert s["agreement"]["kappa"] == 1.0
    assert s["problems"] == {
        "flagged_by_person": 6,
        "caught_by_judge": 6,
        "recall": 1.0,
        "flagged_by_judge": 6,
        "precision": 1.0,
    }
    # RAGAS has no "contradicted": that statement is not a disagreement
    assert s["disagreements"] == []
    assert r["ragas_vs_phase2_judge"] == {
        "statements": 16,
        "observed": 1.0,
        "kappa": 1.0,
    }
    o = r["output_level"]
    assert o["ragas_vs_labels"] == {"pairs": 4, "spearman": 1.0, "mean_abs_diff": 0.0}
    assert [e["ragas_score"] for e in r["per_example"]] == [1.0, 0.75, 0.5, 0.25]
    assert r["trusted"] is True and r["not_trusted_because"] == []
    assert r["errors"] == [] and r["output_level_pending"] == ""


def test_labels_written_by_a_model_never_validate(phase2):
    examples, labels = make_examples(GRADED)
    r = validate(
        examples, labels, agreeing_judge(examples, labels), labelled_by="model"
    )
    assert r["statement_level"]["agreement"]["kappa"] == 1.0
    assert r["trusted"] is False
    assert r["not_trusted_because"] == [
        "the labels were written by a model: only a person's labels validate"
    ]


def test_a_judge_that_misses_problems_is_not_trusted(phase2):
    examples, labels = make_examples(GRADED)
    judge = TableJudge({s["text"]: 1 for ex in examples for s in ex["statements"]})
    r = validate(examples, labels, judge)
    s = r["statement_level"]
    assert s["problems"]["caught_by_judge"] == 0
    assert len(s["disagreements"]) == 6
    assert r["trusted"] is False
    reasons = " | ".join(r["not_trusted_because"])
    assert "caught 0.0 of the flagged statements" in reasons
    assert "Spearman with the labels None" in reasons  # every RAGAS score is 1


def test_unlabelled_statements_block_trust(phase2):
    examples, labels = make_examples(GRADED)
    judge = agreeing_judge(examples, labels)
    labels[("case-001/financial", 1)] = None
    r = validate(examples, labels, judge)
    assert r["statement_level"]["complete"] is False
    assert "15 of 16 statements are labelled" in r["not_trusted_because"]
    # An example with an unlabelled statement has no label share to compare
    assert r["output_level"]["ragas_vs_labels"]["pairs"] == 3


def test_a_blank_sheet_is_reported_not_measured(phase2):
    examples, labels = make_examples(GRADED)
    judge = agreeing_judge(examples, labels)
    blank = dict.fromkeys(labels)
    r = validate(examples, blank, judge)
    assert r["statement_level"]["labelled"] == 0
    assert r["trusted"] is False
    assert "none of the statements is labelled" in r["not_trusted_because"]
    assert "Agreement with the labels: not measured." in rv.render(r)


def test_one_failed_call_is_reported_and_the_run_goes_on(phase2):
    examples, labels = make_examples(GRADED)
    judge = agreeing_judge(examples, labels)
    judge.fail = {"claim 2.1": RuntimeError("Error code: 400 json_validate_failed")}
    r = validate(examples, labels, judge)
    assert len(r["errors"]) == 2  # its verdicts and its score
    assert r["errors"][0].startswith("case-002/financial verdicts: RuntimeError")
    assert r["statement_level"]["ragas_judged"] == 12
    assert r["per_example"][1]["ragas_score"] is None
    assert r["trusted"] is False and "2 RAGAS calls failed" in r["not_trusted_because"]


def test_the_phase2_judge_is_read_from_the_cache_and_a_miss_is_reported(phase2):
    examples, labels = make_examples(GRADED)
    phase2["case-001/financial"] = [S, S, S, U]  # disagrees with RAGAS once
    phase2["case-002/financial"] = [S, S, S, U]
    r = validate(examples, labels, agreeing_judge(examples, labels))
    assert r["ragas_vs_phase2_judge"]["statements"] == 8
    assert r["ragas_vs_phase2_judge"]["observed"] == 0.875
    assert r["phase2_note"].startswith(
        "the Phase 2 judge's verdicts for 2 of 4 examples"
    )
    assert r["output_level"]["ragas_vs_phase2_judge"]["pairs"] == 2


# ── Capacity and a used-up day ────────────────────────────────────────────────


class Capacity:
    """capacity.secure that grants only the steps named."""

    def __init__(self, grant: set[str]):
        self.grant, self.asked = grant, []

    async def __call__(self, needs, hold_id, now=None):
        from app.llm import capacity

        [need] = needs
        assert need.chain == (rj.JUDGE_MODEL,)
        self.asked.append((need.label, need.requests))
        if need.label in self.grant:
            return SimpleNamespace(
                ok=True, retry_after=0, hold=capacity.Hold(hold_id, {})
            )
        return SimpleNamespace(ok=False, retry_after=1200, hold=None)


def test_no_capacity_for_the_verdicts_stops_before_any_call(phase2, monkeypatch):
    from app.llm import capacity

    examples, labels = make_examples(GRADED)
    judge = agreeing_judge(examples, labels)
    cap = Capacity(set())
    monkeypatch.setattr(capacity, "secure", cap)
    with pytest.raises(rm.JudgeUnavailable, match="retry in about 21 minutes"):
        run(rv.validate("use", "person", judge=judge, examples=examples, labels=labels))
    assert judge.prompts == []
    assert cap.asked == [("ragas statement verdicts", 4)]


def test_no_capacity_for_the_scores_leaves_them_pending(phase2, monkeypatch):
    from app.llm import capacity

    examples, labels = make_examples(GRADED)
    judge = agreeing_judge(examples, labels)
    cap = Capacity({"ragas statement verdicts"})
    monkeypatch.setattr(capacity, "secure", cap)
    r = run(rv.validate("use", "person", judge=judge, examples=examples, labels=labels))
    assert cap.asked == [("ragas statement verdicts", 4), ("ragas whole scores", 8)]
    assert {schema for schema, _ in judge.prompts} == {"NLIStatementOutput"}
    assert r["statement_level"]["agreement"]["kappa"] == 1.0
    assert "whole scores (8 requests)" in r["output_level_pending"]
    assert all(e["ragas_score"] is None for e in r["per_example"])
    assert r["trusted"] is False
    assert "## RAGAS faithfulness: validation" in rv.render(r)
    assert "Pending: not enough" in rv.render(r)


def test_a_day_used_up_during_the_scores_keeps_the_verdicts(phase2):
    examples, labels = make_examples(GRADED)
    judge = agreeing_judge(examples, labels)
    calls = 0
    real = judge.agenerate

    async def agenerate(prompt, response_model):
        nonlocal calls
        if response_model.__name__ == "StatementGeneratorOutput":
            calls += 1
            if calls == 3:
                raise rm.JudgeUnavailable(
                    "openai/gpt-oss-20b has used its daily requests"
                )
        return await real(prompt, response_model)

    judge.agenerate = agenerate
    r = validate(examples, labels, judge)
    assert r["statement_level"]["ragas_judged"] == 16
    assert "daily requests" in r["output_level_pending"]
    # Two scores were had; neither is reported alone
    assert all(e["ragas_score"] is None for e in r["per_example"])


# ── Through the real judge and the response cache ─────────────────────────────


class FakeServer:
    """groq.AsyncGroq: answers RAGAS's two faithfulness schemas, every statement supported."""

    requests: ClassVar[list[dict]] = []

    def __init__(self, **_):
        self.chat = SimpleNamespace(completions=self)

    async def create(self, **request):
        from groq.types.chat import ChatCompletion

        type(self).requests.append(request)
        name = request["response_format"]["json_schema"]["name"]
        prompt = request["messages"][-1]["content"]
        texts = [f"claim 1.{n}" for n in (1, 2) if f"claim 1.{n}" in prompt]
        if name == "StatementGeneratorOutput":
            body: dict = {"statements": texts}
        else:
            assert name == "NLIStatementOutput"
            body = {
                "statements": [
                    {"statement": t, "reason": "r", "verdict": 1} for t in texts
                ]
            }
        return ChatCompletion.model_validate(
            {
                "id": "c",
                "object": "chat.completion",
                "created": 0,
                "model": request["model"],
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": json.dumps(body)},
                    }
                ],
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                },
            }
        )


def test_a_second_run_from_the_cache_asks_nothing(phase2, monkeypatch, tmp_path):
    import groq

    FakeServer.requests = []
    monkeypatch.setattr(groq, "AsyncGroq", FakeServer)
    monkeypatch.setattr(faith, "LLM_CACHE", tmp_path / "llm_cache")
    examples, labels = make_examples([[S, U]])
    first = validate(examples, labels, rj.make_judge())
    # The fake splits the answer into exactly the labelled statements, so the
    # score's verdict request is the statement-level one, answered by the cache
    assert first["model_calls"] == {"hits": 1, "live": 2, "refused": 0}
    assert {r["model"] for r in FakeServer.requests} == {rj.JUDGE_MODEL}
    again = run(
        rv.validate(
            "only",
            "person",
            judge=rj.make_judge(),
            secure=False,
            examples=examples,
            labels=labels,
        )
    )
    assert again["model_calls"] == {"hits": 3, "live": 0, "refused": 0}
    assert len(FakeServer.requests) == 2  # nothing new
    assert {k: v for k, v in again.items() if k != "model_calls"} == {
        k: v for k, v in first.items() if k != "model_calls"
    }


def test_only_mode_reports_what_is_not_recorded_yet(phase2, monkeypatch, tmp_path):
    import groq

    FakeServer.requests = []
    monkeypatch.setattr(groq, "AsyncGroq", FakeServer)
    monkeypatch.setattr(faith, "LLM_CACHE", tmp_path / "empty")
    examples, labels = make_examples([[S, U], [S, S]])
    r = run(
        rv.validate(
            "only",
            "person",
            judge=rj.make_judge(),
            secure=False,
            examples=examples,
            labels=labels,
        )
    )
    assert FakeServer.requests == []
    assert r["errors"] == []  # nothing failed: nothing was ever recorded
    assert r["verdicts_not_cached"] == 2
    assert r["output_level_pending"].startswith(
        "2 of 2 whole scores are not in the cache"
    )
    assert r["statement_level"]["ragas_judged"] == 0
    assert r["trusted"] is False


# ── The command ───────────────────────────────────────────────────────────────


def test_the_cli(phase2, monkeypatch, tmp_path, capsys):
    examples, labels = make_examples(GRADED)
    judge = agreeing_judge(examples, labels)
    monkeypatch.setattr(faith, "load_examples", lambda: examples)
    monkeypatch.setattr(faith, "read_labels", lambda path, exs: labels)
    monkeypatch.setattr(rj, "make_judge", lambda: judge)
    monkeypatch.setattr(faith, "LLM_CACHE", tmp_path / "llm_cache")

    from app.llm import capacity

    monkeypatch.setattr(
        capacity, "secure", Capacity({"ragas statement verdicts", "ragas whole scores"})
    )
    out = tmp_path / "out"
    assert rv.main(["--labelled-by", "person", "--out", str(out)]) == 0
    body = json.loads((out / "ragas_validation.json").read_text())
    assert body["trusted"] is True
    report = (out / "ragas_validation.md").read_text()
    assert "**Trusted: yes.**" in report
    assert report in capsys.readouterr().out
    # The scores left for later: exit 75, with what was had written
    monkeypatch.setattr(capacity, "secure", Capacity({"ragas statement verdicts"}))
    assert (
        rv.main(["--labelled-by", "person", "--out", str(out)]) == rm.EXIT_RETRY_LATER
    )
    assert json.loads((out / "ragas_validation.json").read_text())[
        "output_level_pending"
    ]
    # No capacity at all: exit 75, nothing asked
    monkeypatch.setattr(capacity, "secure", Capacity(set()))
    assert (
        rv.main(["--labelled-by", "person", "--out", str(out)]) == rm.EXIT_RETRY_LATER
    )
    # A failed call: exit 1
    judge.fail = {"claim 1.1": RuntimeError("boom")}
    assert (
        rv.main(["--labelled-by", "person", "--cache", "only", "--out", str(out)]) == 1
    )
    # Who labelled is required
    with pytest.raises(SystemExit):
        rv.main(["--out", str(out)])


# ── The committed record ──────────────────────────────────────────────────────


def test_the_committed_verdicts_replay_without_a_model(monkeypatch):
    """Both judges' verdicts on the 30 examples are committed: CACHE=only judges every statement."""
    import groq

    class NoModel(FakeServer):
        async def create(self, **request):
            raise AssertionError("a model was called")

    monkeypatch.setattr(groq, "AsyncGroq", NoModel)
    r = run(rv.validate("only", "model", judge=rj.make_judge(), secure=False))
    s = r["statement_level"]
    assert r["examples"] == 30
    assert r["verdicts_not_cached"] == 0 and r["errors"] == []
    assert s["ragas_judged"] == s["statements_total"] == 272
    assert r["phase2_note"] == ""  # every Phase 2 verdict is cached too
    assert r["ragas_vs_phase2_judge"]["statements"] == 272
    assert r["model_calls"]["live"] == 0
    assert r["trusted"] is False  # model labels never validate
