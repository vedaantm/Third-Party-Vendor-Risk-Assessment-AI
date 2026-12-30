"""
The per-prompt regression tests' provider and verdict (tests/promptfoo, ADR 0035).

No model and no promptfoo here: the provider runs with a fake agent, and
the verdict reads hand-written promptfoo output.
"""

import asyncio
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from app.agents.retry import ModelQuotaExhausted
from app.llm import response_cache
from app.llm.config import PRIMARY_MODEL
from app.llm.response_cache import ResponseCacheMiss

HERE = Path(__file__).resolve().parent / "promptfoo"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(
        f"prompt_tests_{name}", HERE / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


provider = _load("provider")
report = _load("report")


def call(context):
    return asyncio.run(provider.call_api("", {}, context))


def ctx(**test_vars):
    return {
        "vars": {
            "agent": "financial",
            "vendor": "Harbor Ledger",
            "data": {"net_margin": 9.0},
            **test_vars,
        }
    }


def agent_result(**extra):
    return {
        "score": 70.0,
        "confidence": 0.8,
        "explanation": "Healthy.",
        "evidence": ["net margin 9.0"],
        "red_flags": [],
        "reasoning": "The net margin of 9.0 ...",
        "model": PRIMARY_MODEL,
        "prompts": ["financial_system.v1"],
        **extra,
    }


@pytest.fixture
def agent(monkeypatch, tmp_path):
    """The financial agent replaced by fn(state); the cache in a temp folder."""
    monkeypatch.setattr(provider, "LLM_CACHE", tmp_path)
    calls = []

    def install(fn):
        async def fake(state):
            calls.append((state, response_cache.active()))
            return await fn(state)

        monkeypatch.setitem(provider.RUNNERS, "financial", fake)
        return calls

    return install


# ─── Provider ─────────────────────────────────────────────────────────────────


def test_the_agent_gets_its_domain_data_and_returns_what_the_meta_agent_reads(agent):
    async def ok(state):
        return agent_result(internal="not passed on")

    calls = agent(ok)
    out = call(ctx())
    state, cache = calls[0]
    assert state == {
        "vendor_name": "Harbor Ledger",
        "financial_data": {"net_margin": 9.0},
    }
    assert cache is not None and cache.mode == "only"  # CI's default: no model call
    assert set(out["output"]) == set(provider.OUTPUT_FIELDS)
    assert out["output"]["score"] == 70.0
    assert out["metadata"]["model"] == PRIMARY_MODEL
    assert out["metadata"]["cache_keys"] == []


def test_use_mode_lets_the_model_answer(agent, monkeypatch):
    async def ok(state):
        return agent_result()

    calls = agent(ok)
    monkeypatch.setenv("PROMPT_TESTS_CACHE", "use")
    call(ctx())
    assert calls[0][1].mode == "use"


@pytest.mark.parametrize("mode", ["refresh", "off", ""])
def test_a_cache_mode_other_than_only_or_use_is_a_bad_test(agent, monkeypatch, mode):
    async def ok(state):
        return agent_result()

    agent(ok)
    monkeypatch.setenv("PROMPT_TESTS_CACHE", mode)
    out = call(ctx())
    assert out["error"].startswith("bad test: PROMPT_TESTS_CACHE must be only or use")


def test_a_missing_answer_says_what_to_run(agent):
    async def miss(state):
        raise ResponseCacheMiss("no stored answer")

    agent(miss)
    out = call(ctx())
    assert "make eval-prompts-record" in out["error"]
    assert not out["error"].startswith(report.NOT_TRIED)  # a failure, not "retry later"


def test_a_used_up_model_limit_is_not_tried(agent):
    async def quota(state):
        raise ModelQuotaExhausted("The AI model's usage limit is used up")

    agent(quota)
    out = call(ctx())
    assert out["error"].startswith(report.NOT_TRIED)


@pytest.mark.parametrize(
    "extra",
    [{"fallback": True}, {"model": "openai/gpt-oss-20b"}],
    ids=["fallback", "other-model"],
)
def test_an_answer_from_another_model_is_refused(agent, extra):
    async def other(state):
        return agent_result(**extra)

    agent(other)
    out = call(ctx())
    assert "not " + PRIMARY_MODEL in out["error"]


@pytest.mark.parametrize(
    "bad, why",
    [
        ({"agent": "meta"}, "unknown agent 'meta'"),
        ({"data": "net_margin: 9"}, "vars.data must be"),
        ({"vendor": None}, "vars.vendor must be"),
        ({"vendor": "  "}, "vars.vendor must be"),
    ],
)
def test_a_malformed_test_is_an_error_not_a_model_call(agent, bad, why):
    async def never(state):
        raise AssertionError("must not run")

    agent(never)
    out = call(ctx(**bad))
    assert out["error"].startswith("bad test: ") and why in out["error"]


def test_a_test_without_a_vendor_is_an_error(agent):
    async def never(state):
        raise AssertionError("must not run")

    agent(never)
    out = call({"vars": {"agent": "financial", "data": {}}})
    assert out["error"] == "bad test: vars.vendor must be the vendor's name"


def test_every_agent_in_the_config_has_a_runner():
    import yaml

    config = yaml.safe_load((HERE / "promptfooconfig.yaml").read_text())
    agents = {t["vars"]["agent"] for t in config["tests"]}
    assert agents == set(provider.RUNNERS)  # each agent has at least one test
    for t in config["tests"]:
        assert t.get("description"), t
        assert t.get("assert"), t["description"]  # beyond the shared shape check


# ─── Verdict ──────────────────────────────────────────────────────────────────


def results(*rows, tests=None):
    return {
        "config": {"tests": [{}] * (len(rows) if tests is None else tests)},
        "results": {"results": list(rows)},
    }


def passed(name, keys=(), live=0, hits=2):
    return {
        "testCase": {"description": name},
        "success": True,
        "response": {
            "output": {},
            "metadata": {
                "cache_keys": list(keys),
                "cache": {"live": live, "hits": hits},
            },
        },
    }


def failed(name, reason):
    return {
        "testCase": {"description": name},
        "success": False,
        "gradingResult": {
            "componentResults": [
                {"pass": True, "reason": "ok"},
                {"pass": False, "reason": reason},
            ]
        },
        "response": {"output": {}, "metadata": {}},
    }


def errored(name, error):
    return {
        "testCase": {"description": name},
        "success": False,
        "error": error,
        "response": {"error": error},
    }


def verdict_of(tmp_path, data):
    path = tmp_path / "results.json"
    path.write_text(json.dumps(data))
    return report.read(path)


def test_all_passing_is_exit_0(tmp_path):
    v = verdict_of(tmp_path, results(passed("a"), passed("b")))
    assert v.code == 0
    text = report.render(v)
    assert text.startswith(report.MARKER + "\n")
    assert "2 of 2 tests pass; model calls: 0 live, 4 from the cache." in text
    assert "- All tests pass." in text


def test_a_failed_check_is_exit_1_with_the_agents_words(tmp_path):
    v = verdict_of(
        tmp_path, results(passed("a"), failed("b", "score 80, expected <= 64"))
    )
    assert v.code == 1
    assert "| b | **FAIL** | score 80, expected <= 64 |" in report.render(v)


def test_an_errored_test_is_exit_1_although_promptfoo_exits_0(tmp_path):
    v = verdict_of(
        tmp_path,
        results(passed("a"), errored("b", "the cache has no answer for this test")),
    )
    assert v.code == 1
    assert "**ERROR**" in report.render(v)


def test_a_used_up_limit_is_exit_75_unless_something_failed(tmp_path):
    limit = errored("b", report.NOT_TRIED + "the usage limit is used up")
    assert verdict_of(tmp_path, results(passed("a"), limit)).code == 75
    assert verdict_of(tmp_path, results(failed("c", "x"), limit)).code == 1


def test_fewer_results_than_tests_is_exit_1(tmp_path):
    v = verdict_of(tmp_path, results(passed("a"), tests=3))
    assert v.code == 1
    assert "only 1 of the 3 tests in promptfooconfig.yaml ran" in report.render(v)
    assert "All tests pass" not in report.render(v)


def test_a_pipe_in_a_reason_does_not_break_the_table(tmp_path):
    v = verdict_of(tmp_path, results(failed("a", "red flags: ['x | y']")))
    assert "x \\| y" in report.render(v)


def test_main_writes_the_report_and_exits_by_the_verdict(tmp_path, capsys):
    path = tmp_path / "results.json"
    path.write_text(json.dumps(results(failed("a", "nope"))))
    out = tmp_path / "out" / "report.md"
    assert report.main([str(path), "--report", str(out)]) == 1
    written = out.read_text()
    assert "| a | **FAIL** | nope |" in written
    assert capsys.readouterr().out == written + "\n"  # the same report on stdout


@pytest.mark.parametrize("content", [None, "not json", "{}"])
def test_an_unreadable_results_file_is_exit_2(tmp_path, content):
    path = tmp_path / "results.json"
    if content is not None:
        path.write_text(content)
    assert report.main([str(path)]) == 2


def test_uncommitted_lists_only_untracked_cache_files(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    cache = repo / "backend" / "tests" / "promptfoo" / "llm_cache"
    for key in ("aa11", "bb22"):
        (cache / key[:2]).mkdir(parents=True)
        (cache / key[:2] / f"{key}.json").write_text("{}")
    git = [
        "git",
        "-C",
        str(repo),
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
    ]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run(
        [*git, "add", "backend/tests/promptfoo/llm_cache/aa/aa11.json"], check=True
    )
    monkeypatch.setattr(report, "REPO_DIR", repo)
    monkeypatch.setattr(report, "LLM_CACHE", cache)
    assert report.uncommitted({"aa11", "bb22"}) == [cache / "bb" / "bb22.json"]
