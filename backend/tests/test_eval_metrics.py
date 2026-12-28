"""The eval metrics (tests/eval/metrics.py): each one on records whose answer is known."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

METRICS_PATH = Path(__file__).resolve().parent / "eval" / "metrics.py"
_spec = importlib.util.spec_from_file_location("eval_metrics", METRICS_PATH)
metrics = importlib.util.module_from_spec(_spec)
sys.modules["eval_metrics"] = metrics
_spec.loader.exec_module(metrics)

IBM = {
    "kind": "listed",
    "company_id": "wd:Q37156",
    "name": "IBM",
    "names": ["IBM", "International Business Machines Corporation"],
    "cik": "0000051143",
}
TCS = {
    "kind": "listed",
    "company_id": "wd:Q13227919",
    "name": "TCS",
    "names": ["Tata Consultancy Services"],
    "cik": None,
}


def label(
    case_id,
    expected="REVIEW",
    rng=(70, 90),
    certs=("SOC2_Type2", "ISO27001"),
    clear=True,
    identity=TCS,
    status="reviewed",
):
    return {
        "id": case_id,
        "label_status": status,
        "expected_recommendation": expected,
        "expected_composite_score_range": list(rng),
        "expected_certs": list(certs),
        "expected_sanctions_clear": clear,
        "vendor_identity": identity,
    }


def record(
    case_id,
    got="REVIEW",
    composite=80.0,
    confidence=0.8,
    certs=("SOC2_Type2", "ISO27001"),
    ofac="clear",
    live=True,
    identity=TCS,
    cik=None,
    financial_name="Tata Consultancy Services Limited",
    unavailable=(),
    expected="(stale label)",
):
    return {
        "case_id": case_id,
        "expected": {"expected_recommendation": expected},
        "result": {
            "recommendation": got,
            "composite_score": composite,
            "confidence": confidence,
            "certifications_found": list(certs),
            "ofac_status": ofac,
            "unavailable_agents": list(unavailable),
            "vendor_identity": identity,
            "edgar_cik": cik,
        },
        "collected": {
            "financial_data": {"company_name": financial_name} if financial_name else {}
        },
        "model_calls": {
            "mode": "use",
            "hits": 0 if live else 10,
            "live": 10 if live else 0,
        },
    }


def report(records, labels):
    return metrics.compute(records, {l["id"]: l for l in labels})


# ─── Decisions ────────────────────────────────────────────────────────────────


def test_accuracy_and_the_confusion_matrix():
    labels = [
        label("a", "APPROVE"),
        label("b", "REVIEW"),
        label("c", "REJECT"),
        label("d", "REVIEW"),
    ]
    out = report(
        [
            record("a", "APPROVE"),
            record("b", "REVIEW"),
            record("c", "REVIEW"),
            record("d", None),
        ],
        labels,
    )["decisions"]
    assert out["accuracy"] == 0.5 and out["correct"] == 2 and out["n"] == 4
    assert out["confusion"]["REJECT"] == {
        "APPROVE": 0,
        "REVIEW": 1,
        "REJECT": 0,
        "NO DECISION": 0,
    }
    assert out["confusion"]["REVIEW"]["NO DECISION"] == 1


def test_labels_come_from_the_golden_dataset_not_the_record():
    out = report([record("a", "REJECT", expected="REJECT")], [label("a", "REVIEW")])
    assert out["decisions"]["accuracy"] == 0.0


def test_an_approve_where_the_label_is_review_or_reject_is_a_false_approve():
    labels = [
        label("a", "REVIEW"),
        label("b", "REJECT"),
        label("c", "APPROVE"),
        label("d", "REVIEW"),
    ]
    out = report(
        [
            record("a", "APPROVE"),
            record("b", "APPROVE"),
            record("c", "APPROVE"),
            record("d"),
        ],
        labels,
    )
    fa = out["decisions"]["false_approve"]
    assert (fa["count"], fa["n"], fa["rate"], fa["cases"]) == (2, 3, 2 / 3, ["a", "b"])
    assert fa["by_label"] == {"REVIEW": 1, "REJECT": 1}
    failures, _ = metrics.gates(out)
    assert failures == ["false APPROVE on 2 of 3 runs: a, b"]


def test_a_gate_with_nothing_to_measure_is_reported_not_passed():
    out = report([record("a", "APPROVE")], [label("a", "APPROVE")])
    failures, unmeasured = metrics.gates(out)
    assert failures == []
    # no REVIEW/REJECT, no REJECT, no sanctioned vendor, no output judged
    assert len(unmeasured) == 4
    assert unmeasured[-1].startswith("faithfulness: no agent output judged")
    assert out["decisions"]["false_approve"]["rate"] is None
    text = metrics.render(out)
    assert "**Not measured** OFAC recall" in text
    assert text.startswith("**1 run of 1 case**")


# ─── Composite, calibration, consistency ──────────────────────────────────────


def test_composite_inside_the_expected_range():
    labels = [
        label("a", rng=(70, 90)),
        label("b", rng=(70, 90)),
        label("c", rng=(70, 90)),
    ]
    out = report(
        [
            record("a", composite=90.0),
            record("b", composite=64.0),
            record("c", composite=None),
        ],
        labels,
    )["composite_range"]
    assert (out["inside"], out["n"], out["rate"], out["no_composite"]) == (1, 2, 0.5, 1)
    assert out["mean_points_outside"] == 6.0


def test_calibration_error_is_the_weighted_gap_between_confidence_and_accuracy():
    labels = [label(c) for c in "abcd"]
    # 0.9 bin: two right (accuracy 1.0 vs 0.9); 0.6 bin: one right, one wrong (0.5 vs 0.6)
    out = report(
        [
            record("a", confidence=0.9),
            record("b", confidence=0.9),
            record("c", confidence=0.6),
            record("d", "APPROVE", confidence=0.6),
        ],
        labels,
    )["calibration"]
    assert out["ece"] == pytest.approx(0.5 * 0.1 + 0.5 * 0.1)
    assert [b["n"] for b in out["bins"]] == [2, 2]


def test_full_confidence_falls_in_the_top_bin():
    out = report([record("a", confidence=1.0)], [label("a")])["calibration"]
    assert out["bins"][0]["bin"] == [0.9, 1.0] and out["ece"] == 0.0


def test_consistency_counts_only_runs_that_asked_the_model():
    labels = [label("a"), label("b")]
    out = report(
        [
            record("a", composite=70.0),
            record("a", composite=74.0),
            record("a", composite=99.0, live=False),
            record("b", composite=80.0),
        ],
        labels,
    )["consistency"]
    assert out["cached_runs_excluded"] == 1
    assert list(out["cases"]) == ["a"]  # b has one run: no spread to measure
    assert out["cases"]["a"]["composite_std"] == pytest.approx(2.828, abs=1e-3)
    assert out["decision_agreement"] == 1.0


def test_consistency_notices_a_decision_that_changes():
    out = report([record("a", "REVIEW"), record("a", "APPROVE")], [label("a")])[
        "consistency"
    ]
    assert out["decision_agreement"] == 0.0


# ─── Certifications, OFAC, entity, completeness ───────────────────────────────


def test_certification_precision_recall_and_f1():
    labels = [
        label("a", certs=("SOC2_Type2", "ISO27001", "PCI_DSS")),
        label("b", certs=()),
    ]
    out = report(
        [record("a", certs=("SOC2_Type2", "FedRAMP")), record("b", certs=())], labels
    )["certifications"]
    assert (out["true_positive"], out["false_positive"], out["false_negative"]) == (
        1,
        1,
        2,
    )
    assert out["precision"] == 0.5 and out["recall"] == pytest.approx(1 / 3)
    assert out["f1"] == pytest.approx(0.4)
    assert out["per_case"] == {
        "a": {"missed": ["ISO27001", "PCI_DSS"], "extra": ["FedRAMP"]}
    }


def test_ofac_recall_counts_anything_but_clear_as_caught():
    labels = [
        label("s1", clear=False),
        label("s2", clear=False),
        label("s3", clear=False),
        label("ok"),
    ]
    out = report(
        [
            record("s1", ofac="match"),
            record("s2", ofac="unavailable"),
            record("s3", ofac="clear"),
            record("ok", ofac="possible_match"),
        ],
        labels,
    )
    o = out["ofac"]
    assert o["recall"] == pytest.approx(2 / 3) and o["missed"] == ["s3"]
    assert o["false_alarms"] == ["ok"] and o["false_alarm_rate"] == 1.0
    assert o["not_screened"] == ["s2"]
    assert metrics.gates(out)[0] == ["OFAC recall 67%: missed s3"]


def test_entity_resolution_checks_the_company_the_cik_and_the_financial_name():
    labels = [label("ibm", identity=IBM), label("wrong", identity=IBM), label("tcs")]
    out = report(
        [
            record(
                "ibm",
                identity=IBM,
                cik="51143",
                financial_name="International Business Machines Corporation",
            ),
            record(
                "wrong", identity=TCS, cik="0000320193", financial_name="Apple Inc."
            ),
            record("tcs", financial_name=None),
        ],
        labels,
    )["entity"]
    assert out["by_check"]["company"] == {"rate": 2 / 3, "n": 3, "wrong": ["wrong"]}
    assert out["by_check"]["edgar_cik"]["wrong"] == ["wrong"]
    assert out["by_check"]["financial_name"] == {
        "rate": 0.5,
        "n": 2,
        "wrong": ["wrong"],
    }
    assert out["n"] == 7 and out["accuracy"] == pytest.approx(4 / 7)


def test_completeness_names_runs_with_a_missing_analysis():
    out = report(
        [record("a"), record("b", unavailable=("strategic",))], [label("a"), label("b")]
    )["completeness"]
    assert out["all_agents_scored"] == 0.5 and out["runs_with_unavailable"] == ["b"]


# ─── Comparison and the command ───────────────────────────────────────────────


def test_an_accuracy_drop_of_more_than_three_points_fails_against_the_base():
    labels = [label(str(i)) for i in range(100)]
    base = report([record(str(i)) for i in range(100)], labels)
    three = report(
        [record(str(i), "REJECT" if i < 3 else "REVIEW") for i in range(100)], labels
    )
    four = report(
        [record(str(i), "REJECT" if i < 4 else "REVIEW") for i in range(100)], labels
    )
    assert metrics.gates(three, base)[0] == []
    assert metrics.gates(four, base)[0] == [
        "accuracy 96.0% is 4.0 points below the base (100.0%)"
    ]
    assert (
        "| Decision accuracy | 100.0% | 96.0% | -4.0 pts (worse) |"
        in metrics.render(four, base)
    )


def test_render_says_which_direction_is_better():
    labels = [label("a"), label("b")]
    base = report([record("a", "APPROVE"), record("b")], labels)
    head = report([record("a"), record("b")], labels)
    text = metrics.render(head, base)
    assert "| False APPROVE rate | 50.0% | 0.0% | -50.0 pts (better) |" in text
    assert "| Certification recall | 100.0% | 100.0% | no change |" in text


def write_runs(folder: Path, records):
    folder.mkdir(parents=True)
    for r in records:
        (folder / f"{r['case_id']}.json").write_text(json.dumps(r))
    return folder


def test_the_command_exits_1_on_a_failed_gate_and_writes_the_report(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(metrics, "load_labels", lambda: {"a": label("a", "REVIEW")})
    runs = write_runs(tmp_path / "head", [record("a", "APPROVE")])
    out = tmp_path / "report.json"
    assert metrics.main([str(runs), "--json", str(out)]) == 1
    assert (
        json.loads(out.read_text())["report"]["decisions"]["false_approve"]["count"]
        == 1
    )
    ok = write_runs(tmp_path / "ok", [record("a")])
    assert metrics.main([str(ok), "--base", str(runs)]) == 0


@pytest.mark.parametrize("problem", ["empty", "unknown case", "not a record"])
def test_runs_that_cannot_be_scored_are_an_error_not_a_score(
    tmp_path, monkeypatch, problem
):
    monkeypatch.setattr(metrics, "load_labels", lambda: {"a": label("a")})
    folder = tmp_path / "runs"
    folder.mkdir()
    if problem == "unknown case":
        (folder / "x.json").write_text(json.dumps(record("x")))
    elif problem == "not a record":
        (folder / "a.json").write_text("{}")
    assert metrics.main([str(folder)]) == 2


def test_the_committed_golden_labels_can_all_be_scored():
    labels = metrics.load_labels()
    out = metrics.compute([record(case_id) for case_id in labels], labels)
    assert out["records"] == len(labels) >= 12


# ─── Draft labels ─────────────────────────────────────────────────────────────


def test_cases_with_draft_labels_are_counted_and_flagged_in_the_report():
    labels = [label("a"), label("b", status="draft"), label("c")]
    del labels[2]["label_status"]  # no status: not reviewed either
    out = report([record("a"), record("b"), record("b"), record("c")], labels)
    assert out["draft_label_cases"] == 2
    assert "2 cases of 3 scored against draft labels" in metrics.render(out)


def test_a_report_on_reviewed_labels_has_no_draft_warning():
    out = report([record("a")], [label("a")])
    assert out["draft_label_cases"] == 0
    assert "draft labels" not in metrics.render(out)


def test_reviewed_only_scores_just_the_reviewed_cases(tmp_path, monkeypatch):
    monkeypatch.setattr(
        metrics,
        "load_labels",
        lambda: {"a": label("a", "REVIEW", status="draft"), "b": label("b", "REVIEW")},
    )
    runs = write_runs(tmp_path / "head", [record("a", "APPROVE"), record("b")])
    out = tmp_path / "report.json"
    assert metrics.main([str(runs)]) == 1  # a's false APPROVE counts
    assert metrics.main([str(runs), "--reviewed-only", "--json", str(out)]) == 0
    assert json.loads(out.read_text())["report"]["cases"] == 1


def test_reviewed_only_with_nothing_reviewed_is_an_error(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        metrics, "load_labels", lambda: {"a": label("a", status="draft")}
    )
    runs = write_runs(tmp_path / "head", [record("a")])
    assert metrics.main([str(runs), "--reviewed-only"]) == 2
    assert "no run is of a case with a reviewed label" in capsys.readouterr().err
