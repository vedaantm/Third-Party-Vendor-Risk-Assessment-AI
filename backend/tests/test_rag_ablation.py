"""
The RAG ablation (ADR 0041): tests/eval/rag_ablation.py, and top_k in
knowledge_base.retrieve.

A fake replay stands in for the pipeline and the model: it answers each
agent from a table keyed by the agent's exact context and the run's cache
folder, as the response cache would, and refuses in cache-only mode what
it was never asked. No model is called and no committed cache is written.
"""

import asyncio
import contextlib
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


ab = _load("rag_ablation")
harness = _load("harness")
retrieval = _load("retrieval")
AGENTS = ab.AGENTS
ORG = "c0000000-0000-4000-8000-0000000000aa"


def run(coro):
    return asyncio.run(coro)


def retrieve(*args, **kwargs):
    return run(kb.retrieve(*args, **kwargs))


@pytest.fixture(scope="module")
def store():
    with retrieval.eval_store() as s:
        yield s


# ── top_k in production retrieval ─────────────────────────────────────────────


def test_top_k_1_is_production_and_more_adds_chunks_nearest_first(store):
    one = retrieve(store, "Acme", "IT Services", "compliance", ORG)
    assert retrieve(store, "Acme", "IT Services", "compliance", ORG, top_k=1) == one
    three = retrieve(store, "Acme", "IT Services", "compliance", ORG, top_k=3)
    bench, comp = three.queries[0], three.queries[1]
    assert bench.n_results == comp.n_results == 3
    assert bench.used == [h.id for h in bench.hits[:3]]
    assert len(comp.used) == 3
    # Production's chunk stays first: k = 3 extends the context, never reorders it
    first = one.queries[0].used[0]
    assert bench.used[0] == first
    assert three.context.index("IT Services") < three.context.index("Manufacturing")
    assert len(three.context) > len(one.context)


def test_top_k_is_capped_by_the_collection_and_never_below_one(store):
    five = retrieve(store, "Acme", "IT Services", "compliance", ORG, top_k=5)
    assert len(five.queries[0].used) == 5  # every benchmark
    assert len(five.queries[1].used) == 3  # every compliance text
    with pytest.raises(ValueError, match="at least 1"):
        retrieve(store, "Acme", "IT Services", "compliance", ORG, top_k=0)


# ── Settings ──────────────────────────────────────────────────────────────────


def test_settings():
    assert ab.setting("k1") == dict.fromkeys(AGENTS, 1)
    assert ab.setting("off") == dict.fromkeys(AGENTS, 0)
    assert ab.setting("k5")["strategic"] == 5
    one = ab.setting("off:financial")
    assert one["financial"] == 0 and {one[a] for a in AGENTS if a != "financial"} == {1}
    assert len(ab.one_agent_settings()) == 3 * len(AGENTS)
    for bad in ("k2", "k1:financial", "off:legal", ""):
        with pytest.raises(ab.AblationError):
            ab.setting(bad)


class Recorded:
    """A replay source answering rag_context as production retrieved it."""

    def __init__(self, store, recorded: str | None = None):
        self.store, self.recorded = store, recorded

    async def rag_context(self, vendor_name, industry, domain, org_id):
        if self.recorded is not None:
            return self.recorded
        return (
            await kb.retrieve(self.store, vendor_name, industry, domain, org_id)
        ).context

    async def financials(self, vendor):
        return {"from": "inner"}


def test_the_source_sets_each_agents_context(store):
    ks = {**dict.fromkeys(AGENTS, 1), "financial": 0, "compliance": 3}
    src = ab.AblationSource(Recorded(store), store, ks)

    async def context(domain):
        return await src.rag_context("Acme", "IT Services", domain, ORG)

    recorded = retrieve(store, "Acme", "IT Services", "operational", ORG).context
    assert run(context("financial")) == ""
    assert run(context("operational")) == recorded
    three = run(context("compliance"))
    assert (
        three
        == retrieve(store, "Acme", "IT Services", "compliance", ORG, top_k=3).context
    )
    assert run(src.financials(None)) == {"from": "inner"}  # the rest is passed through


def test_k3_refuses_a_store_that_does_not_reproduce_the_recording(store):
    src = ab.AblationSource(
        Recorded(store, recorded="something else"), store, ab.setting("k3")
    )
    with pytest.raises(ab.AblationError, match="does not reproduce"):
        run(src.rag_context("Acme", "IT Services", "financial", ORG))


# ── The layered cache ─────────────────────────────────────────────────────────


def test_the_layered_cache_reads_under_and_writes_only_its_own_root(tmp_path):
    under, own = tmp_path / "main", tmp_path / "ablation"
    main = harness.ResponseCache(under, "use")
    request = {"params": {"model": "m"}, "messages": ["a"]}
    main.store("k" * 64, request, response={"text": "recorded"})
    before = sorted(p.name for p in under.rglob("*.json"))

    layered = ab.LayeredCache(own, "use", under=under)
    assert layered.lookup("k" * 64, request).response == {"text": "recorded"}
    assert layered.stats.hits == 1 and "k" * 64 in layered.used
    new = {"params": {"model": "m"}, "messages": ["b"]}
    assert layered.lookup("n" * 64, new) is None
    layered.store("n" * 64, new, response={"text": "new"})
    assert sorted(p.name for p in under.rglob("*.json")) == before  # main untouched
    assert (own / "nn" / f"{'n' * 64}.json").exists()
    # A repeat folder reads nothing but itself
    assert (
        ab.LayeredCache(tmp_path / "repeat-2", "use").lookup("k" * 64, request) is None
    )


def test_repeats_never_read_the_first_runs_answers():
    first, repeat = ab.cache_for(1, "only"), ab.cache_for(2, "only")
    assert first.root == ab.ABLATION_CACHE and first.under.root == harness.LLM_CACHE
    assert repeat.root == ab.ABLATION / "repeat-2" and repeat.under is None


# ── A whole run, against a fake replay ────────────────────────────────────────


GOOD = {"recommendation": "REVIEW", "composite": 60.0}


class FakeReplay:
    """
    harness.replay: each agent's answer is keyed by its exact context and
    the cache folder, as the response cache keys a request. Without
    retrieval the financial agent scores lower, and Microsoft's decision
    turns into a false APPROVE.
    """

    def __init__(self, store, budget: int = 10_000):
        self.store, self.budget = store, budget
        self.answers: set[tuple] = set()
        self.asked = 0

    async def __call__(self, case, *, cache, wrap):
        src = wrap(Recorded(self.store))
        contexts = {
            a: await src.rag_context(
                case["vendor_name"], case.get("industry"), a, harness.EVAL_ORG
            )
            for a in AGENTS
        }
        keys = {(case["id"], a, contexts[a], str(cache.root)) for a in AGENTS}
        if str(cache.root) == str(ab.ABLATION_CACHE):
            # the first runs also read the main cache, holding every k1 answer
            k1 = ab.AblationSource(Recorded(self.store), self.store, ab.setting("k1"))
            for a in AGENTS:
                c1 = await k1.rag_context(
                    case["vendor_name"], case.get("industry"), a, harness.EVAL_ORG
                )
                self.answers.add((case["id"], a, c1, str(cache.root)))
        missing = keys - self.answers
        live = 0
        if missing and cache.mode == "only":
            raise harness.CacheMisses(f"{case['id']}: {len(missing)} missing")
        if missing:
            if self.budget < 2 * len(missing):
                raise harness.NotEnoughCapacity("the day is used up", 3600)
            self.budget -= 2 * len(missing)
            self.asked += 2 * len(missing)
            self.answers |= missing
            live = 2 * len(missing)
        financial = 40.0 if contexts["financial"] == "" else 50.0
        got = "REVIEW"
        if case["id"] == "case-006":
            got = "REVIEW" if contexts["financial"] else "APPROVE"
        expected = {"case-006": "REVIEW"}.get(case["id"], "REVIEW")
        return {
            "case_id": case["id"],
            "expected": {"expected_recommendation": expected},
            "result": {
                "recommendation": got,
                "composite_score": 55.0 + (5 if contexts["financial"] else 0),
                "agent_scores": {**dict.fromkeys(AGENTS, 60.0), "financial": financial},
                "unavailable_agents": [],
            },
            "model_calls": {"live": live},
        }


@pytest.fixture
def fake(store, monkeypatch):
    replay = FakeReplay(store)
    monkeypatch.setattr(harness, "replay", replay)
    # The same query embeds the same: memoised here only, for speed
    real_retrieve, seen = kb.retrieve, {}

    async def memo(*args, **kwargs):
        key = (args[1:], tuple(sorted(kwargs.items())))
        if key not in seen:
            seen[key] = await real_retrieve(*args, **kwargs)
        return seen[key]

    monkeypatch.setattr(kb, "retrieve", memo)

    @contextlib.contextmanager
    def shared_store():
        yield store

    monkeypatch.setattr(retrieval, "eval_store", shared_store)

    def score_record(record, labels):
        return SimpleScored(record)

    monkeypatch.setattr(ab.metrics, "load_labels", dict)
    monkeypatch.setattr(ab.metrics, "score_record", score_record)
    return replay


class SimpleScored:
    """metrics.Scored, as far as decisions() and composite_range() read it."""

    def __init__(self, record):
        self.case_id = record["case_id"]
        self.expected = record["expected"]["expected_recommendation"]
        self.got = record["result"]["recommendation"]
        self.composite = record["result"]["composite_score"]
        self.expected_range = (58.0, 62.0)

    @property
    def correct(self):
        return self.got == self.expected


CASES = ("case-006", "case-002", "case-046")


def test_a_full_run_compares_every_setting_and_gives_a_verdict(fake):
    s = run(ab.ablate("use", cases=CASES, variance_cases=("case-002",), repeats=3))
    assert s["pending"] == [] and s["failed"] == [] and s["stopped"] == ""
    # k1 is recorded; off, k3 and k5 ask 5 agents x 2 requests per case,
    # and each repeat of k1 and off asks again from its own folder
    assert fake.asked == 3 * 3 * 10 + 2 * 2 * 10
    on, off = s["settings"]["k1"], s["settings"]["off"]
    assert on["correct"] == 3 and on["false_approve"] == 0
    assert off["false_approve"] == 1 and off["false_approve_cases"] == ["case-006"]
    # Without retrieval for financial only, the same false APPROVE: replayed, not asked
    assert s["settings"]["off:financial"]["false_approve"] == 1
    assert s["settings"]["off:compliance"] == {**on, "n": 3}
    v = s["verdicts"]
    assert v["financial"]["choice"] == "k1"
    # compliance's context changes nothing here: off ties, and wins the tie
    assert v["compliance"]["choice"] == "off"
    assert "ties production" in v["compliance"]["why"]
    # The fake answers the same again, so the spread is 0
    assert s["variance"]["k1"]["cases"]["case-002"]["runs"] == 3
    assert s["variance"]["k1"]["mean_std"] == 0.0
    report = ab.render(s)
    assert "| off:financial |" in report and "**k1**" in report


def test_one_agent_settings_ask_nothing(fake):
    run(ab.ablate("use", cases=("case-002",), variance_cases=(), repeats=1))
    asked = fake.asked
    s = run(ab.ablate("use", cases=("case-002",), variance_cases=(), repeats=1))
    assert fake.asked == asked  # everything replayed
    assert len([n for n in s["settings"] if ":" in n]) == 3 * len(AGENTS)


def test_a_used_up_day_stops_asking_and_leaves_the_rest_pending(fake):
    fake.budget = 25  # two settings of one case, then the day is over
    s = run(ab.ablate("use", cases=CASES, variance_cases=(), repeats=1))
    assert s["stopped"].startswith("not enough capacity")
    assert fake.asked == 20
    assert "case-006 k3 run 1" not in s["pending"]
    assert "case-006 k5 run 1" in s["pending"] and "case-046 off run 1" in s["pending"]
    assert "off" not in s["settings"]  # never compared on a part of the cases
    assert s["incomplete_settings"]["off"] == 1
    assert s["verdicts"]["financial"]["choice"] is None
    # The next day continues where it stopped, asking nothing twice
    fake.budget = 10_000
    s = run(ab.ablate("use", cases=CASES, variance_cases=(), repeats=1))
    assert s["pending"] == [] and fake.asked == 3 * 3 * 10


def test_cache_only_asks_nothing_and_lists_what_is_missing(fake):
    s = run(ab.ablate("only", cases=CASES, variance_cases=("case-002",), repeats=2))
    assert fake.asked == 0
    assert list(s["settings"]) == ["k1"]
    assert "case-002 off run 2" in s["pending"]
    assert s["stopped"] == ""


# ── The verdict rule ──────────────────────────────────────────────────────────


def _m(fa, correct, inside):
    return {"false_approve": fa, "correct": correct, "in_range": inside}


def test_the_verdict_puts_false_approves_first_and_ties_to_fewer_chunks():
    by = {
        "k1": _m(0, 6, 1),
        "off:financial": _m(1, 8, 5),  # more correct, but a false APPROVE
        "k3:financial": _m(0, 7, 1),
        "k5:financial": _m(0, 7, 1),
    }
    v = ab.verdict(by, "financial")
    assert v["choice"] == "k3"  # k5 ties k3: fewer chunks
    assert "correct 6 -> 7" in v["why"]
    by["k3:financial"] = by["k5:financial"] = _m(0, 6, 1)
    by["off:financial"] = _m(0, 6, 1)
    assert ab.verdict(by, "financial")["choice"] == "off"
    by["off:financial"] = _m(0, 6, 0)
    assert ab.verdict(by, "financial")["choice"] == "k1"
    del by["k5:financial"]
    assert ab.verdict(by, "financial") == {
        "choice": None,
        "why": "not measured yet: k5:financial",
    }


def test_variance():
    rows = [
        {
            "setting": "off",
            "case_id": "c",
            "run": r,
            "composite": v,
            "recommendation": d,
        }
        for r, v, d in ((1, 50.0, "REVIEW"), (2, 54.0, "REVIEW"), (3, 58.0, "APPROVE"))
    ]
    v = ab.variance(rows)["off"]
    assert v["cases"]["c"]["std"] == 4.0 and v["cases"]["c"]["same_decision"] is False
    assert v["mean_std"] == 4.0 and v["same_decision"] == 0


# ── The command ───────────────────────────────────────────────────────────────


def test_the_cli(fake, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ab, "CASES", ("case-002",))
    monkeypatch.setattr(ab, "VARIANCE_CASES", ())

    real = ab.ablate

    async def small(cache_mode):
        return await real(cache_mode, cases=("case-002",), variance_cases=(), repeats=1)

    monkeypatch.setattr(ab, "ablate", small)
    out = tmp_path / "out"
    assert ab.main(["--cache", "only", "--out", str(out)]) == ab.EXIT_RETRY_LATER
    assert ab.main(["--out", str(out)]) == 0
    body = json.loads((out / "ablation.json").read_text())
    assert body["pending"] == [] and "k5" in body["settings"]
    assert (out / "ablation.md").read_text() in capsys.readouterr().out


# ── The real pipeline ─────────────────────────────────────────────────────────


def test_production_k1_replays_every_case_from_the_committed_cache(store):
    """Every case's k1 answers are committed: the baseline asks no model."""
    golden = harness.load_cases()
    for cid in ab.CASES:
        row = run(ab.run_once(golden[cid], "k1", 1, store, "only"))
        assert row["model_calls"]["live"] == 0
        assert row["recommendation"] in ("APPROVE", "REVIEW", "REJECT")
