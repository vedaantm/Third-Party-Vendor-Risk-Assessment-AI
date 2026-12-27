"""
Replay mode (ADR 0022): sources (app/orchestrator/sources.py), the
collect/assess split (app/orchestrator/pipeline.py) and the eval harness
(tests/eval/harness.py). The collectors and agents are faked; nothing here
reaches the network or a model.
"""

import asyncio
import datetime as dt
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import vendors

from app.orchestrator import pipeline, sources
from app.orchestrator.sources import (
    RecordingSource,
    ReplaySource,
    Snapshot,
    SnapshotError,
    SnapshotMismatch,
    plain,
)

HARNESS_PATH = Path(__file__).parent / "eval" / "harness.py"
_spec = importlib.util.spec_from_file_location("eval_harness", HARNESS_PATH)
harness = importlib.util.module_from_spec(_spec)
sys.modules["eval_harness"] = harness
_spec.loader.exec_module(harness)


def run(coro):
    return asyncio.run(coro)


PROFILE = {
    "company_name": "Buyer",
    "industry": "Financial Services",
    "contract_value": 1.0,
    "contract_years": 1,
    "risk_appetite": "medium",
    "priorities": [],
    "dealbreakers": ["active OFAC sanctions"],
    "nice_to_have": [],
}
OKTA = vendors.OKTA
CASE = {
    "id": "case-x",
    "vendor_name": "Okta",
    "vendor_identity": OKTA.as_dict(),
    "client_profile": PROFILE,
    "expected_recommendation": "REVIEW",
    "expected_composite_score_range": [80, 95],
    "expected_certs": ["SOC2_Type2"],
    "expected_sanctions_clear": True,
}


class FakeNumpyFloat:
    """Stands in for numpy.float64, which yfinance returns."""

    def __init__(self, v):
        self.v = v

    def item(self):
        return self.v


class FakeLive:
    """The collectors, with the awkward types the real ones return."""

    def __init__(self):
        self.calls = []

    async def financials(self, vendor):
        self.calls.append("financials")
        return {
            "industry": "Software",
            "ebitda": FakeNumpyFloat(2e9),
            "revenue_growth": 12.5,
            "as_of": dt.date(2026, 12, 1),
            "segments": ("cloud", "identity"),
        }

    async def compliance(self, vendor_name, industry):
        self.calls.append("compliance")
        return {
            "ofac_status": "clear",
            "ofac_clear": True,
            "ofac_matches": [],
            "news_red_flags": [],
            "recent_news": [],
            "industry": industry,
        }

    async def certifications(self, vendor, step):
        self.calls.append("certifications")
        return {
            "certifications_found": ["SOC2_Type2"],
            "certification_evidence_tiers": {"SOC2_Type2": "VERIFIED_REGISTRY"},
            "regulatory_frameworks_disclosed": [],
            "evidence": ["10-K"],
            "sources_checked": ["EDGAR"],
            "edgar_cik": "1",
        }

    async def rag_context(self, vendor_name, industry, domain, org_id):
        self.calls.append(f"rag:{domain}")
        return f"benchmarks for {domain}" if domain != "strategic" else ""


def recorded(case=CASE, live=None):
    snap = Snapshot(
        case_id=case["id"],
        vendor_name=case["vendor_name"],
        identity=case["vendor_identity"],
        client_profile=case["client_profile"],
        org_id=harness.EVAL_ORG,
    )
    source = RecordingSource(live or FakeLive(), snap)
    collected = run(
        pipeline.collect(
            source, harness.vendor_of(case), case["client_profile"], harness.EVAL_ORG
        )
    )
    return snap, collected


# ── What a snapshot keeps ─────────────────────────────────────────────────────


def test_plain_gives_what_json_gives_back():
    assert plain(
        {
            "a": FakeNumpyFloat(1.5),
            "d": dt.datetime(2026, 1, 2, 3, 4),
            "t": (1, 2),
            "s": {"b", "a"},
        }
    ) == {"a": 1.5, "d": "2026-01-02T03:04:00", "t": [1, 2], "s": ["a", "b"]}


def test_an_unknown_type_is_refused_not_stringified():
    with pytest.raises(TypeError, match="object"):
        plain({"x": object()})


def test_recording_run_and_replays_see_exactly_the_same_input():
    snap, while_recording = recorded()
    snap = Snapshot.from_json(snap.to_json())
    first = run(pipeline.collect(ReplaySource(snap), OKTA, PROFILE, harness.EVAL_ORG))
    second = run(pipeline.collect(ReplaySource(snap), OKTA, PROFILE, harness.EVAL_ORG))
    assert first == second == while_recording
    assert first.financial_data["ebitda"] == 2e9  # the numpy value, as JSON gives it
    assert first.financial_data["segments"] == ["cloud", "identity"]


def test_every_collector_call_is_recorded_once():
    live = FakeLive()
    snap, _ = recorded(live=live)
    assert [c["method"] for c in snap.calls] == [
        "financials",
        "compliance",
        "certifications",
        *["rag_context"] * 5,
    ]
    # The company itself, not the name: another company of the same name is another call
    assert snap.calls[0]["args"] == {"vendor": OKTA.as_dict()}
    assert snap.calls[1]["args"] == {"vendor_name": "Okta", "industry": "Software"}
    assert snap.calls[2]["args"] == {"vendor": OKTA.as_dict()}
    assert {
        c["args"]["org_id"] for c in snap.calls if c["method"] == "rag_context"
    } == {harness.EVAL_ORG}


def test_a_replay_never_reaches_the_live_collectors(monkeypatch):
    snap, _ = recorded()

    def boom(*a, **k):
        raise AssertionError("live collector called during replay")

    for name in (
        "scrape_vendor_financials",
        "scrape_vendor_compliance",
        "discover_certifications",
    ):
        monkeypatch.setattr(sources, name, boom)
    from app.services import rag_service

    monkeypatch.setattr(rag_service, "retrieve_context", boom)
    run(pipeline.collect(ReplaySource(snap), OKTA, PROFILE, harness.EVAL_ORG))


def test_a_question_the_snapshot_cannot_answer_is_an_error_not_a_guess():
    snap, _ = recorded()
    other = {**PROFILE}
    replay = ReplaySource(snap)
    with pytest.raises(SnapshotMismatch, match=r"compliance.*Healthcare"):
        run(replay.compliance("Okta", "Healthcare"))
    with pytest.raises(SnapshotMismatch, match="rag_context"):
        run(pipeline.collect(replay, OKTA, other, "another-org"))


def test_changing_a_replayed_answer_does_not_change_the_next_replay():
    snap, _ = recorded()
    replay = ReplaySource(snap)
    first = run(replay.financials(OKTA))
    first["ebitda"] = -1
    assert run(replay.financials(OKTA))["ebitda"] == 2e9


@pytest.mark.parametrize(
    "text, message",
    [
        ("not json", "not valid JSON"),
        ('{"schema": 99}', "schema 99, expected 2"),
        ('{"schema": 1}', "schema 1, expected 2"),  # recorded before identities
        ("[]", "schema None"),
        ('{"schema": 2, "case_id": "x"}', "missing"),
        (
            (
                '{"schema": 2, "case_id": "x", "vendor_name": "v", "identity": {}, '
                '"client_profile": {}, "org_id": "o", "calls": [{"method": "financials"}]}'
            ),
            "missing",
        ),
    ],
)
def test_a_bad_snapshot_is_refused_with_a_reason(text, message):
    with pytest.raises(SnapshotError, match=message):
        Snapshot.from_json(text)


def test_snapshot_files_are_stable_and_written_whole(tmp_path, monkeypatch):
    snap, _ = recorded()
    path = tmp_path / "s" / "case-x.json"
    snap.save(path)
    text = path.read_text()
    assert text == snap.to_json() and text.endswith("\n")
    assert Snapshot.load(path).calls == snap.calls

    def fail(*a):
        raise OSError("disk full")

    monkeypatch.setattr(sources.os, "replace", fail)
    with pytest.raises(OSError):
        snap.save(tmp_path / "s" / "case-y.json")
    assert sorted(p.name for p in (tmp_path / "s").iterdir()) == ["case-x.json"]


# ── The pipeline's two halves ─────────────────────────────────────────────────


def fake_agents(monkeypatch, seen):
    async def sleep(_):
        return None

    monkeypatch.setattr(pipeline, "asyncio", SimpleNamespace(sleep=sleep))

    def agent(name):
        async def run_agent(state):
            seen.setdefault(name, []).append(
                json.dumps(state[f"{name}_data"], sort_keys=True)
            )
            return {
                "score": 80.0,
                "confidence": 0.9,
                "explanation": "ok",
                "evidence": [],
                "red_flags": [],
                "reasoning": "r",
            }

        return run_agent

    for name in pipeline.AGENTS:
        monkeypatch.setattr(pipeline, f"run_{name}_agent", agent(name))


def test_assess_gives_the_agents_identical_input_on_every_replay(monkeypatch):
    seen: dict[str, list[str]] = {}
    fake_agents(monkeypatch, seen)
    snap, _ = recorded()
    for _ in range(2):
        collected = run(
            pipeline.collect(ReplaySource(snap), OKTA, PROFILE, harness.EVAL_ORG)
        )
        run(pipeline.assess(collected, "Okta", PROFILE, harness.DEFAULT_WEIGHTS, "e"))
    assert set(seen) == set(pipeline.AGENTS)
    assert all(len(set(inputs)) == 1 for inputs in seen.values())
    assert "benchmarks for financial" in seen["financial"][0]
    assert "rag_context" not in seen["strategic"][0]  # none retrieved


def test_assess_does_not_change_what_was_collected(monkeypatch):
    fake_agents(monkeypatch, {})
    _, collected = recorded()
    before = json.dumps(collected.__dict__, sort_keys=True)
    outcome = run(
        pipeline.assess(collected, "Okta", PROFILE, harness.DEFAULT_WEIGHTS, "e")
    )
    assert json.dumps(collected.__dict__, sort_keys=True) == before
    assert outcome.response["certifications_found"] == ["SOC2_Type2"]
    assert outcome.response["agent_scores"] == {n: 80.0 for n in pipeline.AGENTS}


# ── The harness ───────────────────────────────────────────────────────────────


def test_record_then_check(tmp_path):
    path = run(harness.record(CASE, root=tmp_path, live=FakeLive()))
    assert path == tmp_path / "case-x.json"
    assert run(harness.check([CASE], root=tmp_path)) == []


def test_record_keeps_an_existing_snapshot_unless_forced(tmp_path):
    run(harness.record(CASE, root=tmp_path, live=FakeLive()))
    with pytest.raises(harness.HarnessError, match="--force"):
        run(harness.record(CASE, root=tmp_path, live=FakeLive()))
    run(harness.record(CASE, root=tmp_path, live=FakeLive(), force=True))


class GapLive(FakeLive):
    """FakeLive with one source that could not be read."""

    def __init__(self, gap):
        super().__init__()
        self.gap = gap

    async def compliance(self, vendor_name, industry):
        data = await super().compliance(vendor_name, industry)
        if self.gap == "ofac":
            data.update(ofac_status="unavailable", ofac_clear=None)
        return data

    async def certifications(self, vendor, step):
        data = await super().certifications(vendor, step)
        if self.gap == "judge":
            from app.services.certs.judge import UNCHECKED

            data["uncertain"] = [UNCHECKED]
        if self.gap == "csa":
            data["sources_unavailable"] = ["CSA STAR registry"]
        return data


@pytest.mark.parametrize(
    "gap, reason",
    [
        ("judge", "the certification judge was unavailable"),
        ("csa", "CSA STAR registry was unavailable"),
        ("ofac", "the OFAC SDN list could not be loaded"),
    ],
)
def test_a_recording_with_an_unread_source_is_not_saved(tmp_path, gap, reason):
    """That input would be frozen into every later eval of the case."""
    with pytest.raises(harness.IncompleteRecording, match=reason):
        run(harness.record(CASE, root=tmp_path, live=GapLive(gap)))
    assert not (tmp_path / "case-x.json").exists()


def test_record_stops_when_the_judge_cannot_be_covered(tmp_path):
    import time

    from app.llm import capacity
    from app.services.certs.judge import judge_chain

    for model in judge_chain():
        capacity._local[model] = capacity.Observation(100, 0, time.time())
    try:
        with pytest.raises(harness.NotEnoughCapacity):
            run(harness.record(CASE, root=tmp_path, live=FakeLive()))
    finally:
        for model in judge_chain():
            capacity._local.pop(model, None)
    assert not (tmp_path / "case-x.json").exists()


def _record_cli(monkeypatch, tmp_path, outcomes):
    """harness record --all over cases a, b, c; outcomes says what recording each does."""
    cases = {i: {**CASE, "id": i} for i in ("a", "b", "c")}
    tried = []

    async def fake_record(case, force=False):
        tried.append(case["id"])
        outcome = outcomes.get(case["id"])
        if outcome:
            raise outcome
        return tmp_path / f"{case['id']}.json"

    monkeypatch.setattr(harness, "load_cases", lambda: cases)
    monkeypatch.setattr(harness, "record", fake_record)
    monkeypatch.setattr(harness, "snapshot_path", lambda i: tmp_path / f"{i}.json")
    return tried


def test_record_missing_skips_cases_that_have_a_snapshot(monkeypatch, tmp_path):
    tried = _record_cli(monkeypatch, tmp_path, {})
    (tmp_path / "b.json").write_text("{}")
    assert harness.main(["record", "--all", "--missing"]) == 0
    assert tried == ["a", "c"]


def test_record_stops_for_capacity_and_says_try_later(monkeypatch, tmp_path):
    tried = _record_cli(
        monkeypatch, tmp_path, {"b": harness.NotEnoughCapacity("later", 60)}
    )
    assert harness.main(["record", "--all"]) == harness.EXIT_RETRY_LATER
    assert tried == ["a", "b"]  # c is not tried: the account is out


def test_record_goes_on_past_an_incomplete_case_and_fails_at_the_end(
    monkeypatch, tmp_path
):
    tried = _record_cli(
        monkeypatch, tmp_path, {"a": harness.IncompleteRecording("a not saved")}
    )
    assert harness.main(["record", "--all"]) == 1
    assert tried == ["a", "b", "c"]


@pytest.mark.parametrize(
    "change, problem",
    [
        (
            {
                "vendor_name": "Okta, Inc.",
                "vendor_identity": {**OKTA.as_dict(), "name": "Okta, Inc."},
            },
            "vendor 'Okta'",
        ),
        # Same name, another company: the snapshot is of the wrong one
        (
            {
                "vendor_identity": {
                    **OKTA.as_dict(),
                    "company_id": "wd:Q1",
                    "yahoo_symbol": "X",
                }
            },
            "company 'wd:Q55627388'",
        ),
        (
            {"client_profile": {**PROFILE, "dealbreakers": []}},
            "a different client profile",
        ),
    ],
)
def test_a_snapshot_for_something_else_is_refused(tmp_path, change, problem):
    run(harness.record(CASE, root=tmp_path, live=FakeLive()))
    [line] = run(harness.check([{**CASE, **change}], root=tmp_path))
    assert problem in line and "record it again" in line


def test_check_names_a_missing_snapshot(tmp_path):
    [line] = run(harness.check([CASE], root=tmp_path))
    assert "no snapshot; record it first" in line


def test_replay_runs_the_production_pipeline_and_records_the_result(
    tmp_path, monkeypatch
):
    seen: dict[str, list[str]] = {}
    fake_agents(monkeypatch, seen)
    run(harness.record(CASE, root=tmp_path, live=FakeLive()))
    result = run(harness.replay(CASE, root=tmp_path))
    assert result["case_id"] == "case-x"
    assert result["expected"]["expected_recommendation"] == "REVIEW"
    assert result["result"]["agent_scores"]["financial"] == 80.0
    assert result["collected"]["financial_data"]["ebitda"] == 2e9
    path = harness.write_run(result, tmp_path / "runs")
    assert json.loads(path.read_text())["case_id"] == "case-x"


def test_replay_stops_when_the_account_cannot_cover_it(tmp_path, monkeypatch):
    import time

    from app.llm import capacity
    from app.llm.config import PRIMARY_MODEL

    fake_agents(monkeypatch, {})
    run(harness.record(CASE, root=tmp_path, live=FakeLive()))
    for model in (PRIMARY_MODEL, "openai/gpt-oss-20b"):
        capacity._local[model] = capacity.Observation(100, 1, time.time())
    with pytest.raises(harness.NotEnoughCapacity) as stopped:
        run(harness.replay(CASE, root=tmp_path))
    assert stopped.value.retry_after > 0


def test_the_golden_cases_load_with_a_client_profile_each():
    cases = harness.load_cases()
    assert len(cases) >= 12
    assert all(set(c["client_profile"]) == set(PROFILE) for c in cases.values())


def test_every_golden_case_names_the_company_it_evaluates():
    for case in harness.load_cases().values():
        vendor = harness.vendor_of(case)  # a valid identity, named as the case is
        assert vendor.kind in ("listed", "unlisted"), case["id"]
        if vendor.kind == "listed":
            assert vendor.domain, case["id"]
            # A listing with no quote (Moscow Exchange) must say so, not slip in.
            no_quote = "no-market-data" in case.get("tags", [])
            assert bool(vendor.yahoo_symbol) is not no_quote, case["id"]


def test_a_case_whose_identity_is_named_otherwise_is_refused():
    case = {**CASE, "vendor_identity": {**OKTA.as_dict(), "name": "Okta, Inc."}}
    with pytest.raises(harness.HarnessError, match="named 'Okta, Inc.'"):
        harness.vendor_of(case)
    with pytest.raises(harness.HarnessError, match="no valid vendor_identity"):
        harness.vendor_of({**CASE, "vendor_identity": {"kind": "listed"}})


def test_pick():
    cases = {"a": {"id": "a"}, "b": {"id": "b"}}
    assert harness.pick(cases, ["b", "a", "b"], False) == [{"id": "b"}, {"id": "a"}]
    assert harness.pick(cases, [], True) == list(cases.values())
    with pytest.raises(harness.HarnessError, match="no such case: c"):
        harness.pick(cases, ["c"], False)
    with pytest.raises(harness.HarnessError, match="--all"):
        harness.pick(cases, [], False)


def test_every_committed_snapshot_replays_cleanly():
    """A snapshot that no longer answers the pipeline's questions fails here, not in an eval."""
    cases = harness.load_cases()
    committed = [cases[p.stem] for p in sorted(harness.SNAPSHOTS.glob("*.json"))]
    assert run(harness.check(committed)) == []


def test_check_and_replay_never_open_the_rag_store():
    """Opening it seeds the real Chroma folder; the harness reads snapshots only."""
    import os
    import subprocess

    from conftest import TEST_ENV

    code = (
        "import runpy, sys; runpy.run_path('tests/eval/harness.py', run_name='x'); "
        "print('app.services.rag_service' in sys.modules)"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=Path(__file__).parent.parent,
        env={**os.environ, **TEST_ENV},
        check=False,
        timeout=120,
    )
    assert out.stdout.strip().splitlines()[-1] == "False", out.stderr[-2000:]


# ── The response cache through the real agents (ADR 0026) ─────────────────────


class FakeGroqServer:
    """
    groq.AsyncGroq for every model the agents build: a reasoning call gets
    prose, a scoring call (it sends a JSON schema) gets a score.
    """

    calls = 0

    def __init__(self, **_):
        self.chat = SimpleNamespace(completions=self)

    async def create(self, **request):
        from groq.types.chat import ChatCompletion

        type(self).calls += 1
        scoring = "response_format" in request
        content = (
            json.dumps(
                {
                    "score": 70.0 + type(self).calls,
                    "explanation": "ok",
                    "evidence": [],
                    "confidence": 0.9,
                    "red_flags": [],
                }
            )
            if scoring
            else f"reasoning #{type(self).calls}"
        )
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
                        "message": {"role": "assistant", "content": content},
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
def fake_groq(monkeypatch):
    import groq

    async def sleep(_):
        return None

    monkeypatch.setattr(pipeline, "asyncio", SimpleNamespace(sleep=sleep))
    FakeGroqServer.calls = 0
    monkeypatch.setattr(groq, "AsyncGroq", FakeGroqServer)
    return FakeGroqServer


def scores(result):
    return result["result"]["agent_scores"], result["result"]["composite_score"]


def test_a_second_replay_is_answered_from_the_cache_with_the_same_result(
    tmp_path, fake_groq
):
    run(harness.record(CASE, root=tmp_path, live=FakeLive()))
    cache_root = tmp_path / "llm_cache"
    first = run(
        harness.replay(CASE, root=tmp_path, cache=harness.ResponseCache(cache_root))
    )
    live_calls = fake_groq.calls
    # Two calls per agent: reasoning, then scoring
    assert live_calls == 2 * len(pipeline.AGENTS)
    assert (
        first["model_calls"]["live"] == live_calls and first["model_calls"]["hits"] == 0
    )

    second = run(
        harness.replay(
            CASE, root=tmp_path, cache=harness.ResponseCache(cache_root, "only")
        )
    )
    assert fake_groq.calls == live_calls  # not one more request
    assert second["model_calls"] == {
        "mode": "only",
        "hits": live_calls,
        "live": 0,
        "refused": 0,
        "unreadable": 0,
        "live_by_model": {},
    }
    assert scores(second) == scores(first)
    assert second["result"]["recommendation"] == first["result"]["recommendation"]


def test_without_the_cache_the_model_is_asked_again(tmp_path, fake_groq):
    run(harness.record(CASE, root=tmp_path, live=FakeLive()))
    first = run(harness.replay(CASE, root=tmp_path))
    second = run(harness.replay(CASE, root=tmp_path))
    assert first["model_calls"] == {"mode": "off"}
    assert fake_groq.calls == 4 * len(pipeline.AGENTS)
    # The fake answers differently each time, as a real model may
    assert scores(second) != scores(first)


def test_a_cache_only_replay_that_needs_the_model_fails_the_case(tmp_path, fake_groq):
    run(harness.record(CASE, root=tmp_path, live=FakeLive()))
    with pytest.raises(harness.CacheMisses, match="no stored answer"):
        run(
            harness.replay(
                CASE, root=tmp_path, cache=harness.ResponseCache(tmp_path / "c", "only")
            )
        )
    assert fake_groq.calls == 0


def test_prune_needs_every_case(tmp_path):
    assert harness.main(["replay", "case-001", "--prune"]) == 2
    assert harness.main(["replay", "--all", "--prune", "--cache", "off"]) == 2


def test_assess_paces_model_requests_unless_told_none_are_sent(monkeypatch):
    waits: list[float] = []

    async def sleep(seconds):
        waits.append(seconds)

    fake_agents(monkeypatch, {})
    monkeypatch.setattr(pipeline, "asyncio", SimpleNamespace(sleep=sleep))
    snap, _ = recorded()
    collected = run(
        pipeline.collect(ReplaySource(snap), OKTA, PROFILE, harness.EVAL_ORG)
    )
    run(pipeline.assess(collected, "Okta", PROFILE, harness.DEFAULT_WEIGHTS, "e"))
    assert waits == [pipeline.COOLDOWN_SECONDS] + [
        pipeline.AGENT_SPACING_SECONDS
    ] * len(pipeline.AGENTS)
    waits.clear()
    run(
        pipeline.assess(
            collected, "Okta", PROFILE, harness.DEFAULT_WEIGHTS, "e", pace=False
        )
    )
    assert waits == []


def test_only_a_cache_only_replay_skips_the_pacing(tmp_path, fake_groq, monkeypatch):
    paced: list[bool] = []
    assess = pipeline.assess

    async def spy(*args, pace=True, **kwargs):
        paced.append(pace)
        return await assess(*args, pace=pace, **kwargs)

    monkeypatch.setattr(pipeline, "assess", spy)
    run(harness.record(CASE, root=tmp_path, live=FakeLive()))
    root = tmp_path / "c"
    for mode in ("use", "only", "refresh"):
        run(
            harness.replay(CASE, root=tmp_path, cache=harness.ResponseCache(root, mode))
        )
    run(harness.replay(CASE, root=tmp_path))
    assert paced == [True, False, True, True]
