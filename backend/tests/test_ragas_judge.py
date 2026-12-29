"""
The free RAGAS judge and local embeddings (ADR 0039): tests/eval/ragas_judge.py.

The judge runs through the real response cache and LangChain's Groq client,
against a fake Groq server that answers each RAGAS schema. No model is
called and the committed cache is never written: each test caches in tmp.
"""

import asyncio
import importlib.util
import json
import math
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest

from app.llm.config import PRIMARY_MODEL

EVAL = Path(__file__).parent / "eval"


def _load(name):
    if f"eval_{name}" in sys.modules:
        return sys.modules[f"eval_{name}"]
    spec = importlib.util.spec_from_file_location(f"eval_{name}", EVAL / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


rj = _load("ragas_judge")
rm = _load("rag_metrics")
harness = _load("harness")
faith = _load("faithfulness")


def run(coro):
    return asyncio.run(coro)


class FakeJudgeServer:
    """groq.AsyncGroq: answers RAGAS's three schemas; remembers every request."""

    requests: ClassVar[list[dict]] = []
    fail: ClassVar[list[Exception]] = []  # raised, in order, before answering

    def __init__(self, **_):
        self.chat = SimpleNamespace(completions=self)

    async def create(self, **request):
        from groq.types.chat import ChatCompletion

        type(self).requests.append(request)
        if type(self).fail:
            raise type(self).fail.pop(0)
        name = request["response_format"]["json_schema"]["name"]
        if name == "AnswerRelevanceOutput":
            body = {"question": "What is the risk of this vendor?", "noncommittal": 0}
        elif name == "NLIStatementOutput":
            body = {
                "statements": [
                    {"statement": "s1", "reason": "in the data", "verdict": 1},
                    {"statement": "s2", "reason": "not in the data", "verdict": 0},
                    {"statement": "s3", "reason": "in the data", "verdict": 1},
                ]
            }
        elif name == "StatementGeneratorOutput":
            body = {"statements": ["s1", "s2", "s3"]}
        else:
            raise AssertionError(f"unexpected schema {name}")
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
                    "prompt_tokens": 10,
                    "completion_tokens": 10,
                    "total_tokens": 20,
                },
            }
        )


@pytest.fixture
def server(monkeypatch):
    import groq

    FakeJudgeServer.requests = []
    FakeJudgeServer.fail = []
    monkeypatch.setattr(groq, "AsyncGroq", FakeJudgeServer)

    async def no_sleep(_):
        return None

    monkeypatch.setattr(rj.asyncio, "sleep", no_sleep)
    return FakeJudgeServer


@pytest.fixture(scope="module")
def run_folder(tmp_path_factory):
    """A real replay of a recorded smoke case, answered by the committed cache."""
    cases = harness.load_cases()
    record = run(
        harness.replay(
            cases["case-006"], cache=harness.ResponseCache(harness.LLM_CACHE, "only")
        )
    )
    folder = tmp_path_factory.mktemp("run")
    harness.write_run(record, folder)
    return folder


@pytest.fixture
def tmp_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(faith, "LLM_CACHE", tmp_path / "llm_cache")
    return tmp_path / "llm_cache"


class Embeddings:
    """Stand-in for LocalEmbeddings: one vector for every text."""

    def __new__(cls):
        from ragas.embeddings.base import BaseRagasEmbedding

        class Same(BaseRagasEmbedding):
            def embed_text(self, text, **_):
                return [1.0, 0.5]

            async def aembed_text(self, text, **_):
                return [1.0, 0.5]

        return Same()


# ── The judge ─────────────────────────────────────────────────────────────────


def test_the_judge_is_free_and_is_not_the_agents_model():
    assert rj.JUDGE_MODEL == "openai/gpt-oss-20b"
    assert rj.JUDGE_MODEL != PRIMARY_MODEL
    assert rj.JUDGE["model"] == rj.JUDGE_MODEL
    assert rj.REQUESTS_PER_SAMPLE == 2 + rm.RELEVANCY_STRICTNESS == 3


def test_every_judge_request_is_the_judge_model_strict_and_low_effort(server):
    from ragas.metrics.collections.faithfulness.util import StatementGeneratorOutput

    judge = rj.make_judge()
    got = run(judge.agenerate("Split this answer.", StatementGeneratorOutput))
    assert got == StatementGeneratorOutput(statements=["s1", "s2", "s3"])
    [request] = server.requests
    assert request["model"] == rj.JUDGE_MODEL
    assert request["reasoning_effort"] == rj.JUDGE_EFFORT
    assert request["max_tokens"] == rj.JUDGE_MAX_TOKENS
    assert request["response_format"]["type"] == "json_schema"
    assert request["response_format"]["json_schema"]["strict"] is True


def test_a_short_rate_limit_is_waited_out(server):
    from ragas.metrics.collections.faithfulness.util import StatementGeneratorOutput

    server.fail = [
        RuntimeError("Error code: 429 rate_limit_exceeded. Please try again in 1.5s.")
    ]
    got = run(rj.make_judge().agenerate("x", StatementGeneratorOutput))
    assert got.statements == ["s1", "s2", "s3"]
    assert len(server.requests) == 2


def test_a_used_up_day_stops_with_judge_unavailable(server):
    from ragas.metrics.collections.faithfulness.util import StatementGeneratorOutput

    server.fail = [
        RuntimeError(
            "Error code: 429 rate_limit_exceeded: Limit 200000, Used 199990 on tokens "
            "per day (TPD). Please try again in 2h13m5s."
        )
    ]
    with pytest.raises(rm.JudgeUnavailable, match="daily requests or tokens"):
        run(rj.make_judge().agenerate("x", StatementGeneratorOutput))
    assert len(server.requests) == 1  # not asked again


def test_another_error_is_not_retried(server):
    from ragas.metrics.collections.faithfulness.util import StatementGeneratorOutput

    server.fail = [RuntimeError("Error code: 400 invalid schema")]
    with pytest.raises(RuntimeError, match="invalid schema"):
        run(rj.make_judge().agenerate("x", StatementGeneratorOutput))
    assert len(server.requests) == 1


# ── Embeddings ────────────────────────────────────────────────────────────────


def test_local_embeddings_are_minilm_and_rank_similar_text_nearer():
    e = rj.make_embeddings()
    a = e.embed_text("What is the financial risk of Okta?")
    b = run(e.aembed_text("How financially risky is Okta?"))
    c = e.embed_text("Recipe for lemon cake")
    assert len(a) == 384 and all(isinstance(x, float) for x in a)
    assert e.embed_text("What is the financial risk of Okta?") == a  # deterministic

    def cos(x, y):
        return sum(i * j for i, j in zip(x, y)) / math.sqrt(
            sum(i * i for i in x) * sum(j * j for j in y)
        )

    assert cos(a, b) > cos(a, c) + 0.3
    assert e.embed_texts(["x", "y"]) == [e.embed_text("x"), e.embed_text("y")]


# ── Judging runs through the cache ────────────────────────────────────────────


def test_judging_a_run_twice_asks_the_model_once(server, run_folder, tmp_cache):
    first = run(
        rj.judge_runs([run_folder], "use", embeddings=Embeddings(), secure=False)
    )
    agents = len(harness.pipeline.AGENTS)
    assert first["model_calls"]["live"] == agents * rj.REQUESTS_PER_SAMPLE
    assert len(server.requests) == agents * rj.REQUESTS_PER_SAMPLE
    rows = first["samples"]
    assert [r["agent"] for r in rows] == list(harness.pipeline.AGENTS)
    assert all(r["faithfulness"] == round(2 / 3, 4) and r["error"] == "" for r in rows)
    assert all(r["answer_relevancy"] == 1.0 for r in rows)
    assert first["judge"] == rj.JUDGE
    # Every judge request is cached under the judge's model only
    assert {req["model"] for req in server.requests} == {rj.JUDGE_MODEL}

    second = run(
        rj.judge_runs([run_folder], "only", embeddings=Embeddings(), secure=False)
    )
    assert second["model_calls"] == {
        "hits": agents * rj.REQUESTS_PER_SAMPLE,
        "live": 0,
        "refused": 0,
    }
    assert len(server.requests) == agents * rj.REQUESTS_PER_SAMPLE  # nothing new
    assert second["samples"] == first["samples"]
    assert second["summary"] == first["summary"]


def test_only_mode_with_an_empty_cache_reaches_no_model(server, run_folder, tmp_cache):
    body = run(
        rj.judge_runs([run_folder], "only", embeddings=Embeddings(), secure=False)
    )
    assert server.requests == []
    assert body["summary"]["all"]["errors"] == len(harness.pipeline.AGENTS)
    assert all("ResponseCacheMiss" in r["error"] for r in body["samples"])


def test_not_enough_capacity_stops_before_any_call(
    server, run_folder, tmp_cache, monkeypatch
):
    from app.llm import capacity

    async def refuse(needs, hold_id, now=None):
        [need] = needs
        assert need.chain == (rj.JUDGE_MODEL,)
        assert need.requests == rj.REQUESTS_PER_SAMPLE * len(harness.pipeline.AGENTS)
        return SimpleNamespace(ok=False, retry_after=600, hold=None)

    monkeypatch.setattr(capacity, "secure", refuse)
    with pytest.raises(rm.JudgeUnavailable, match="retry in about 11 minutes"):
        run(rj.judge_runs([run_folder], "use", embeddings=Embeddings()))
    assert server.requests == []


def test_a_used_up_day_mid_run_stops_the_run(server, run_folder, tmp_cache):
    server.fail = [
        RuntimeError(
            "429 rate_limit_exceeded on requests per day (RPD). Please try again in 3h."
        )
    ]
    with pytest.raises(rm.JudgeUnavailable):
        run(rj.judge_runs([run_folder], "use", embeddings=Embeddings(), secure=False))
    assert len(server.requests) == 1


def test_the_cli(server, run_folder, tmp_cache, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(rj, "make_embeddings", Embeddings)

    from app.llm import capacity

    async def no_capacity_check(needs, hold_id, now=None):
        return SimpleNamespace(ok=True, retry_after=0, hold=capacity.Hold(hold_id, {}))

    monkeypatch.setattr(capacity, "secure", no_capacity_check)
    out = tmp_path / "out"
    assert rj.main([str(run_folder), "--out", str(out)]) == 0
    body = json.loads((out / "generation.json").read_text())
    assert body["summary"]["all"]["samples"] == len(harness.pipeline.AGENTS)
    report = (out / "generation.md").read_text()
    assert report.startswith("## Generation metrics (RAGAS)")
    assert f"Judge: {rj.JUDGE_MODEL} at low effort" in report
    assert report in capsys.readouterr().out
    # A cache-only run of a fresh cache: errors, exit 1
    monkeypatch.setattr(faith, "LLM_CACHE", tmp_path / "empty")
    assert rj.main([str(run_folder), "--cache", "only", "--out", str(out)]) == 1
    # A day used up: exit 75
    server.fail = [
        RuntimeError(
            "429 rate_limit_exceeded tokens per day (TPD). Please try again in 5h."
        )
    ]
    monkeypatch.setattr(faith, "LLM_CACHE", tmp_path / "fresh")
    assert rj.main([str(run_folder), "--out", str(out)]) == rm.EXIT_RETRY_LATER
    # No run records: exit 2
    assert rj.main([str(tmp_path / "nothing"), "--out", str(out)]) == 2
