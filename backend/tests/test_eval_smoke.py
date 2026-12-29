"""
The eval smoke set and its gate (tests/eval/smoke.py, ADR 0034).

The set: it still covers each kind of case it is there for. The gate:
compare() on fake runs whose verdict is known. The base replay: in a real
git worktree, with the model-free replay faked. Determinism: two replays
of committed smoke cases from the committed cache give the same numbers.
"""

import asyncio
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

SMOKE_PATH = Path(__file__).resolve().parent / "eval" / "smoke.py"
_spec = importlib.util.spec_from_file_location("eval_smoke", SMOKE_PATH)
smoke = importlib.util.module_from_spec(_spec)
sys.modules["eval_smoke"] = smoke
_spec.loader.exec_module(smoke)
harness, metrics = smoke.harness, smoke.metrics

TCS = {
    "kind": "listed",
    "company_id": "wd:Q13227919",
    "name": "TCS",
    "names": ["Tata Consultancy Services"],
    "cik": None,
}


def label(case_id, expected="REVIEW", clear=True):
    return {
        "id": case_id,
        "label_status": "reviewed",
        "expected_recommendation": expected,
        "expected_composite_score_range": [70, 90],
        "expected_certs": ["SOC2_Type2"],
        "expected_sanctions_clear": clear,
        "vendor_identity": TCS,
    }


def record(case_id, got="REVIEW", ofac="clear"):
    return {
        "case_id": case_id,
        "expected": {},
        "result": {
            "recommendation": got,
            "composite_score": 80.0,
            "confidence": 0.8,
            "certifications_found": ["SOC2_Type2"],
            "ofac_status": ofac,
            "unavailable_agents": [],
            "vendor_identity": TCS,
            "edgar_cik": None,
        },
        "collected": {
            "financial_data": {"company_name": "Tata Consultancy Services Limited"}
        },
        "model_calls": {"mode": "only", "hits": 10, "live": 0},
    }


def replayed(*records, missing=None):
    return smoke.Replayed(
        Path("runs"), records=list(records), missing=dict(missing or {}), hits=10
    )


@pytest.fixture
def labelled(monkeypatch):
    """Twenty labels: a1..a4 APPROVE, r1..r6 REJECT (r1, r2 sanctioned), v1..v10 REVIEW."""
    labels = {}
    for i in range(1, 5):
        labels[f"a{i}"] = label(f"a{i}", "APPROVE")
    for i in range(1, 7):
        labels[f"r{i}"] = label(f"r{i}", "REJECT", clear=i > 2)
    for i in range(1, 11):
        labels[f"v{i}"] = label(f"v{i}", "REVIEW")
    monkeypatch.setattr(metrics, "load_labels", lambda: labels)
    return labels


def correct(labels, **overrides):
    """A right run for every label; overrides: case -> record."""
    out = []
    for case_id, lab in labels.items():
        if case_id in overrides:
            if overrides[case_id] is not None:
                out.append(overrides[case_id])
            continue
        sanctioned = not lab["expected_sanctions_clear"]
        out.append(
            record(
                case_id,
                lab["expected_recommendation"],
                "match" if sanctioned else "clear",
            )
        )
    return out


# ─── The set ──────────────────────────────────────────────────────────────────

GOLDEN = {c["id"]: c for c in harness.load_cases().values()}
SET = smoke.load_smoke()
SET_ROWS = json.loads(smoke.SMOKE.read_text(encoding="utf-8"))["cases"]


def test_the_smoke_set_is_twenty_distinct_golden_cases():
    assert len(SET) == smoke.SMOKE_SIZE == 20
    assert len(set(SET)) == 20
    assert [i for i in SET if i not in GOLDEN] == []


def test_every_smoke_case_has_a_snapshot_to_replay():
    assert [i for i in SET if not harness.snapshot_path(i).exists()] == []


def test_each_reason_starts_with_the_cases_label():
    for row in SET_ROWS:
        assert row["why"].startswith(
            GOLDEN[row["id"]]["expected_recommendation"] + ":"
        ), row


def test_the_set_holds_every_decision():
    counts = {d: 0 for d in ("APPROVE", "REVIEW", "REJECT")}
    for i in SET:
        counts[GOLDEN[i]["expected_recommendation"]] += 1
    # Enough APPROVEs that a false APPROVE gate means something, and REJECTs
    # for each way a vendor is rejected
    assert counts["APPROVE"] >= 4
    assert counts["REJECT"] >= 5
    assert counts["REVIEW"] >= 5


@pytest.mark.parametrize(
    "tag",
    [
        "screen-match",  # OFAC: an exact SDN match
        "screen-possible-match",  # OFAC: a fuzzy match on a sanctioned vendor
        "ofac-false-alarm",  # OFAC: a clean vendor the screen flags
        "going-concern",
        "going-concern-near-miss",
        "government-buyer",
        "dealbreaker",
        "private",
        "name-collision",
        "fedramp-subsidiary",
        "fedramp-name-variant",
    ],
)
def test_the_set_covers_each_hard_kind_of_case(tag):
    assert [i for i in SET if tag in (GOLDEN[i].get("tags") or [])], tag


def test_the_set_holds_an_unlisted_vendor():
    assert any(GOLDEN[i]["vendor_identity"]["kind"] == "unlisted" for i in SET)


def test_a_case_listed_twice_is_refused(tmp_path):
    path = tmp_path / "smoke.json"
    path.write_text(json.dumps({"cases": [{"id": "case-001"}, {"id": "case-001"}]}))
    with pytest.raises(smoke.SmokeError, match="twice"):
        smoke.load_smoke(path)


@pytest.mark.parametrize("text", ["not json", '{"cases": [{"name": "x"}]}', "[]"])
def test_a_malformed_set_is_refused(tmp_path, text):
    path = tmp_path / "smoke.json"
    path.write_text(text)
    with pytest.raises(smoke.SmokeError, match="not a smoke set"):
        smoke.load_smoke(path)


def test_recorded_is_every_case_with_a_snapshot_in_dataset_order(tmp_path):
    (tmp_path / "b.json").write_text("{}")
    (tmp_path / "c.json").write_text("{}")
    cases = {"a": {}, "b": {}, "c": {}}
    assert smoke.recorded(cases, tmp_path) == ["b", "c"]


# ─── The gate ─────────────────────────────────────────────────────────────────


def test_a_change_that_changes_nothing_passes(labelled):
    runs = correct(labelled)
    out = smoke.compare(list(labelled), replayed(*runs), replayed(*runs), strict=True)
    assert out.failures == []
    assert out.text.startswith(smoke.MARKER + "\n")
    assert "| Decision accuracy | 100.0% | 100.0% | no change |" in out.text
    assert "- All gates pass." in out.text


def test_a_false_approve_fails(labelled):
    head = correct(labelled, r3=record("r3", "APPROVE"))
    out = smoke.compare(
        list(labelled), replayed(*head), replayed(*correct(labelled)), strict=True
    )
    assert any(f.startswith("false APPROVE on 1 of") for f in out.failures)


def test_a_missed_sanctioned_vendor_fails(labelled):
    head = correct(labelled, r1=record("r1", "REJECT", ofac="clear"))
    out = smoke.compare(
        list(labelled), replayed(*head), replayed(*correct(labelled)), strict=True
    )
    assert [f for f in out.failures if f.startswith("OFAC recall")] == [
        "OFAC recall 50%: missed r1"
    ]


def test_a_false_approve_fails_even_on_a_case_the_base_could_not_replay(labelled):
    # The base cannot replay r3, so the table leaves it out; the absolute
    # gates must still see it
    head = correct(labelled, r3=record("r3", "APPROVE"))
    base = replayed(
        *correct(labelled, r3=None), missing={"r3": "no snapshot at the base"}
    )
    out = smoke.compare(list(labelled), replayed(*head), base, strict=True)
    assert any(f.startswith("false APPROVE") for f in out.failures)
    assert out.report["cases"] == 20  # the verdict is on every case
    assert out.base["cases"] == 19  # the comparison on the shared ones
    assert "compares the 19 cases the base replayed too; the gates cover all 20" in (
        out.text
    )
    assert "- `r3`: base: no snapshot at the base" in out.text


def test_an_accuracy_drop_of_more_than_three_points_fails(labelled):
    # One wrong case in 20 is 5 points
    head = correct(labelled, v1=record("v1", "REJECT"))
    out = smoke.compare(
        list(labelled), replayed(*head), replayed(*correct(labelled)), strict=True
    )
    assert out.failures == ["accuracy 95.0% is 5.0 points below the base (100.0%)"]
    assert "| Decision accuracy | 100.0% | 95.0% | -5.0 pts (worse) |" in out.text


def test_an_accuracy_gain_passes(labelled):
    base = correct(labelled, v1=record("v1", "REJECT"))
    out = smoke.compare(
        list(labelled), replayed(*correct(labelled)), replayed(*base), strict=True
    )
    assert out.failures == []
    assert "+5.0 pts (better)" in out.text


def test_without_a_base_only_the_absolute_gates_apply(labelled):
    head = correct(labelled, v1=record("v1", "REJECT"))
    out = smoke.compare(list(labelled), replayed(*head), None, strict=True)
    assert out.failures == []
    assert out.base is None
    assert "| Metric | Value |" in out.text


def test_a_base_that_replays_nothing_is_said_not_passed(labelled):
    base = replayed(missing={c: "the cache has no answer" for c in labelled})
    out = smoke.compare(list(labelled), replayed(*correct(labelled)), base, strict=True)
    assert out.failures == []
    assert (
        "- **Not measured** change against the base: the base could replay none of "
        "these cases"
    ) in out.text


def test_a_smoke_case_missing_from_the_cache_fails_the_pr_gate(labelled):
    head = replayed(
        *correct(labelled, v10=None),
        missing={"v10": "the cache has no answer for some of its model calls"},
    )
    out = smoke.compare(list(labelled), head, None, strict=True)
    assert out.failures[0].startswith(
        "1 smoke case(s) could not be replayed from the committed cache: run "
        "`make eval-smoke`"
    )
    assert "- `v10`: the cache has no answer" in out.text


def test_a_case_both_sides_missed_keeps_both_reasons(labelled):
    head = replayed(*correct(labelled, v10=None), missing={"v10": "no answer here"})
    base = replayed(*correct(labelled, v10=None), missing={"v10": "no answer there"})
    out = smoke.compare(list(labelled), head, base, strict=True)
    assert "- `v10`: no answer here; base: no answer there" in out.text


def test_a_case_missing_from_the_cache_is_only_reported_nightly(labelled):
    head = replayed(*correct(labelled, v10=None), missing={"v10": "no answer"})
    out = smoke.compare(list(labelled), head, None, strict=False)
    assert out.failures == []
    assert "## Eval: every recorded case" in out.text
    assert "- `v10`: no answer" in out.text


def partial(case_id, *agents):
    r = record(case_id)
    r["result"]["unavailable_agents"] = list(agents)
    return r


def test_a_smoke_case_decided_without_every_analysis_fails_the_pr_gate(labelled):
    # The decision is right, but it was made on two of the five analyses.
    head = replayed(*correct(labelled, v10=partial("v10", "operational", "strategic")))
    out = smoke.compare(list(labelled), head, None, strict=True)
    assert out.failures == [
        (
            "1 smoke case(s) decided without every analysis: v10 (operational, "
            "strategic did not answer). Run `make eval-smoke` again once the "
            "model's limit resets"
        )
    ]
    assert "All gates pass" not in out.text


def test_a_case_decided_without_every_analysis_is_only_reported_nightly(labelled):
    head = replayed(*correct(labelled, v10=partial("v10", "operational")))
    out = smoke.compare(list(labelled), head, None, strict=False)
    assert out.failures == []
    assert "- `v10`: operational did not answer" in out.text


def test_nothing_replayed_is_an_error_that_says_what_to_do(labelled):
    with pytest.raises(smoke.SmokeError, match="make eval-smoke"):
        smoke.compare(["v1"], replayed(missing={"v1": "no answer"}), None, strict=True)


def test_each_failure_is_listed_once(labelled):
    head = replayed(
        *correct(
            labelled,
            r3=record("r3", "APPROVE"),
            r1=record("r1", "REJECT", ofac="clear"),
            v10=None,
        ),
        missing={"v10": "no answer"},
    )
    out = smoke.compare(list(labelled), head, replayed(*correct(labelled)), strict=True)
    assert len(out.failures) == 4  # missing case, false APPROVE, OFAC, accuracy
    for failure in out.failures:
        assert out.text.count(f"- **FAIL** {failure}") == 1, failure
    assert "All gates pass" not in out.text


# ─── The CLI ──────────────────────────────────────────────────────────────────


@pytest.fixture
def fake_replays(monkeypatch, labelled):
    """main() with replays faked: set head/base to the runs they return."""
    state = {"head": replayed(*correct(labelled)), "base": None, "calls": []}

    async def head(ids, cache_mode, out):
        state["calls"].append(("head", list(ids), cache_mode))
        return state["head"]

    def base(ref, ids, out):
        state["calls"].append(("base", ref, list(ids)))
        return state["base"]

    monkeypatch.setattr(smoke, "replay_head", head)
    monkeypatch.setattr(smoke, "replay_base", base)
    monkeypatch.setattr(smoke, "uncommitted", lambda used: [])
    return state


def test_the_cli_passes_and_writes_the_report_and_metrics(
    tmp_path, fake_replays, labelled, capsys
):
    fake_replays["base"] = replayed(*correct(labelled))
    report, data = tmp_path / "report.md", tmp_path / "metrics.json"
    code = smoke.main(
        [
            "--cases",
            *labelled,
            "--base",
            "origin/main",
            "--out",
            str(tmp_path / "runs"),
            "--report",
            str(report),
            "--json",
            str(data),
        ]
    )
    assert code == 0
    assert fake_replays["calls"] == [
        ("head", list(labelled), "only"),  # CI never asks the model by default
        ("base", "origin/main", list(labelled)),
    ]
    assert report.read_text().startswith(smoke.MARKER)
    assert capsys.readouterr().out == report.read_text()
    saved = json.loads(data.read_text())
    assert saved["failures"] == []
    assert saved["head"]["decisions"]["accuracy"] == 1.0


def test_the_cli_exits_1_on_a_failed_gate(fake_replays, labelled, tmp_path):
    fake_replays["head"] = replayed(*correct(labelled, r3=record("r3", "APPROVE")))
    assert smoke.main(["--cases", *labelled, "--out", str(tmp_path)]) == 1


def test_the_cli_exits_2_on_an_unusable_run(fake_replays, tmp_path, capsys):
    fake_replays["head"] = replayed(missing={"v1": "no answer"})
    assert smoke.main(["--cases", "v1", "--out", str(tmp_path)]) == 2
    assert "error: no case could be replayed" in capsys.readouterr().err


# ─── The head replay, with the pipeline faked ─────────────────────────────────


@pytest.fixture
def fake_pipeline(monkeypatch, tmp_path):
    """replay_head over cases v1..v4 (v3 has no snapshot); outcomes[case] decides each."""
    snaps = tmp_path / "snapshots"
    snaps.mkdir()
    for c in ("v1", "v2", "v4"):
        (snaps / f"{c}.json").write_text("{}")
    outcomes: dict = {}
    tried: list = []

    async def replay(case, *, cache):
        tried.append(case["id"])
        outcome = outcomes.get(case["id"], "ok")
        if outcome == "miss":
            raise harness.CacheMisses(f"{case['id']}: 2 model call(s) have no answer")
        if outcome == "capacity":
            raise harness.NotEnoughCapacity("the model is out of requests today", 600)
        return record(case["id"])

    monkeypatch.setattr(
        harness, "load_cases", lambda: {c: {"id": c} for c in ("v1", "v2", "v3", "v4")}
    )
    monkeypatch.setattr(
        harness, "snapshot_path", lambda c, root=None: snaps / f"{c}.json"
    )
    monkeypatch.setattr(harness, "replay", replay)
    monkeypatch.setattr(harness, "LLM_CACHE", tmp_path / "cache")
    return outcomes, tried


def test_the_head_replays_each_case_and_says_why_one_was_not(fake_pipeline, tmp_path):
    outcomes, tried = fake_pipeline
    outcomes["v2"] = "miss"
    got = asyncio.run(
        smoke.replay_head(["v1", "v2", "v3", "v4"], "only", tmp_path / "o")
    )
    assert [r["case_id"] for r in got.records] == ["v1", "v4"]
    assert got.missing == {
        "v2": "the cache has no answer for some of its model calls",
        "v3": "no snapshot recorded",
    }
    assert tried == ["v1", "v2", "v4"]
    assert (tmp_path / "o" / "v1.json").exists()  # each run is written
    assert got.stopped is None


def test_out_of_capacity_keeps_what_was_replayed_and_stops_asking(
    fake_pipeline, tmp_path
):
    outcomes, tried = fake_pipeline
    outcomes["v2"] = "capacity"
    got = asyncio.run(smoke.replay_head(["v1", "v2", "v4"], "use", tmp_path / "o"))
    assert [r["case_id"] for r in got.records] == ["v1"]
    assert tried == ["v1", "v2"]  # v4 is not even tried
    assert got.stopped == "the model is out of requests today"
    assert got.missing == {
        "v2": "not tried: the model is out of requests today",
        "v4": "not tried: the model is out of requests today",
    }


def test_an_unknown_case_is_refused_before_anything_runs(fake_pipeline, tmp_path):
    _, tried = fake_pipeline
    with pytest.raises(smoke.SmokeError, match="not golden cases: nope"):
        asyncio.run(smoke.replay_head(["v1", "nope"], "only", tmp_path))
    assert tried == []


@pytest.fixture
def cli_labels(monkeypatch):
    labels = {c: label(c) for c in ("v1", "v2", "v3", "v4")}
    monkeypatch.setattr(metrics, "load_labels", lambda: labels)
    monkeypatch.setattr(smoke, "uncommitted", lambda used: [])


def test_the_smoke_set_out_of_capacity_reports_and_exits_75(
    fake_pipeline, cli_labels, tmp_path, capsys
):
    outcomes, _ = fake_pipeline
    outcomes["v2"] = "capacity"
    code = smoke.main(["--cases", "v1", "v2", "--cache", "use", "--out", str(tmp_path)])
    assert code == 75  # not a verdict yet: run it again later
    out, err = capsys.readouterr()
    assert "- `v2`: not tried: the model is out of requests today" in out
    assert "run it again later" in err


def test_out_of_capacity_before_any_case_exits_75(fake_pipeline, cli_labels, tmp_path):
    outcomes, _ = fake_pipeline
    outcomes["v1"] = "capacity"
    assert smoke.main(["--cases", "v1", "--cache", "use", "--out", str(tmp_path)]) == 75


def test_the_nightly_run_out_of_capacity_reports_what_it_has(
    monkeypatch, fake_pipeline, cli_labels, tmp_path, capsys
):
    outcomes, _ = fake_pipeline
    outcomes["v4"] = "capacity"
    monkeypatch.setattr(smoke, "recorded", lambda cases: ["v1", "v2", "v4"])
    code = smoke.main(["--all-recorded", "--cache", "use", "--out", str(tmp_path)])
    assert code == 0  # the cases it replayed pass; the rest wait for tomorrow
    assert "- `v4`: not tried" in capsys.readouterr().out


def test_the_cli_names_the_cache_files_to_commit(
    monkeypatch, fake_replays, labelled, tmp_path, capsys
):
    entry = (
        smoke.REPO_DIR / "backend" / "tests" / "eval" / "llm_cache" / "ab" / "x.json"
    )
    monkeypatch.setattr(smoke, "uncommitted", lambda used: [entry])
    smoke.main(["--cases", *labelled, "--cache", "use", "--out", str(tmp_path)])
    err = capsys.readouterr().err
    assert "1 cache entry these cases need are not committed" in err
    assert "backend/tests/eval/llm_cache/ab/x.json" in err
    assert "git add backend/tests/eval/llm_cache/\n" not in err  # never everything


# ─── Git: committed cache entries and the base worktree ───────────────────────


def _git(cwd, *args):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A git repo laid out like this one, with smoke and harness pointed at it."""
    root = tmp_path / "repo"
    ev = root / "backend" / "tests" / "eval"
    (ev / "snapshots").mkdir(parents=True)
    (ev / "llm_cache" / "aa").mkdir(parents=True)
    (ev / "golden_dataset.json").write_text(
        json.dumps({"cases": [{"id": "c1"}, {"id": "c2"}, {"id": "c3"}]})
    )
    (ev / "snapshots" / "c1.json").write_text("{}")
    (ev / "snapshots" / "c2.json").write_text("{}")
    (ev / "llm_cache" / "aa" / "committed.json").write_text("{}")
    _git(tmp_path, "init", "-q", str(root))
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "base")
    # Working copy only: an answer the head has and has not committed
    (ev / "llm_cache" / "aa" / "new.json").write_text('{"new": true}')
    monkeypatch.setattr(smoke, "REPO_DIR", root)
    monkeypatch.setattr(harness, "LLM_CACHE", ev / "llm_cache")
    return root


def test_uncommitted_lists_only_the_cache_entries_git_does_not_track(repo):
    cache = harness.LLM_CACHE
    (cache / "aa" / "aanew.json").write_text("{}")
    (cache / "aa" / "aaold.json").write_text("{}")
    _git(repo, "add", str(cache / "aa" / "aaold.json"))
    _git(repo, "commit", "-q", "-m", "old")
    assert smoke.uncommitted({"aanew", "aaold"}) == [cache / "aa" / "aanew.json"]


def _real_worktrees():
    return subprocess.run(
        ["git", "worktree", "list"],
        cwd=Path(__file__).resolve().parent,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def test_the_base_is_replayed_in_a_worktree_from_the_heads_cache(repo, monkeypatch):
    real_before = _real_worktrees()
    real_run = subprocess.run
    seen = {}

    def run(cmd, **kw):
        if cmd[0] != "uv":
            return real_run(cmd, **kw)
        cwd = Path(kw["cwd"])
        seen["cwd"], seen["cmd"], seen["env"] = cwd, cmd, kw["env"]
        # The head's uncommitted answer was copied in before the replay
        seen["copied"] = (cwd / "tests/eval/llm_cache/aa/new.json").read_text()
        out = Path(cmd[cmd.index("--out") + 1])
        out.mkdir(parents=True, exist_ok=True)
        (out / "c1.json").write_text(json.dumps(record("c1")))
        return subprocess.CompletedProcess(cmd, 1, "", "c2: cache miss")

    monkeypatch.setattr(smoke.subprocess, "run", run)
    out = repo.parent / "base-runs"
    result = smoke.replay_base("HEAD", ["c1", "c2", "c3", "c9"], out)

    assert [r["case_id"] for r in result.records] == ["c1"]
    assert result.missing == {
        "c2": "the cache has no answer for some of the base's model calls",
        "c3": "no snapshot at the base",
        "c9": "not a golden case at the base",
    }
    assert seen["copied"] == '{"new": true}'
    assert seen["cmd"][:7] == [
        "uv",
        "run",
        "--locked",
        "--quiet",
        "python",
        "tests/eval/harness.py",
        "replay",
    ]
    assert seen["cmd"][7:9] == ["c1", "c2"]
    assert seen["cmd"][9:11] == ["--cache", "only"]  # the base never asks the model
    assert seen["env"]["GROQ_API_KEY"]  # settings load without a real key
    assert "VIRTUAL_ENV" not in seen["env"]
    assert not seen["cwd"].exists()  # the worktree is removed
    worktrees = real_run(
        ["git", "worktree", "list"], cwd=repo, capture_output=True, text=True
    ).stdout
    assert len(worktrees.strip().splitlines()) == 1
    assert _real_worktrees() == real_before  # this repo was never touched


def test_a_base_replay_that_crashes_is_an_error_and_cleans_up(repo, monkeypatch):
    real_run = subprocess.run
    seen = {}

    def run(cmd, **kw):
        if cmd[0] != "uv":
            return real_run(cmd, **kw)
        seen["cwd"] = Path(kw["cwd"])
        return subprocess.CompletedProcess(cmd, 2, "", "Traceback\nImportError: x")

    monkeypatch.setattr(smoke.subprocess, "run", run)
    with pytest.raises(smoke.SmokeError, match=r"exit 2\):\nTraceback\nImportError"):
        smoke.replay_base("HEAD", ["c1"], repo.parent / "out")
    assert not seen["cwd"].exists()


def test_an_unknown_base_is_an_error(repo):
    with pytest.raises(smoke.SmokeError, match="rev-parse"):
        smoke.replay_base("no-such-ref", ["c1"], repo.parent / "out")


# ─── Determinism: the committed cache, replayed twice ─────────────────────────

# An APPROVE and a sanctioned REJECT: both gates' cases
TWICE = ["case-006", "case-033"]


def _comparable(record):
    """A run record without what differs between any two runs (ids, times, paths)."""
    keep = json.loads(json.dumps(record, sort_keys=True, default=str))
    keep.pop("_path")
    keep["result"].pop("evaluation_id")  # a fresh id per run
    keep["run"].pop("at")  # when it ran
    keep["run"].pop("seconds")  # how long it took: 0.1 one run, 0.2 the next
    return keep


def test_two_replays_from_the_committed_cache_give_the_same_numbers(tmp_path):
    before = sorted(p.name for p in harness.LLM_CACHE.glob("*/*.json"))
    first = asyncio.run(smoke.replay_head(TWICE, "only", tmp_path / "one"))
    second = asyncio.run(smoke.replay_head(TWICE, "only", tmp_path / "two"))

    assert first.missing == {} and second.missing == {}
    assert first.live == second.live == 0  # no model was asked
    labels = metrics.load_labels()
    assert metrics.compute(first.records, labels) == metrics.compute(
        second.records, labels
    )
    assert [_comparable(r) for r in first.records] == [
        _comparable(r) for r in second.records
    ]
    # Replaying from the cache only reads it
    assert sorted(p.name for p in harness.LLM_CACHE.glob("*/*.json")) == before
