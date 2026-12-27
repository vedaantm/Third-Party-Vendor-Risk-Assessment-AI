"""
Labelling discipline (tests/eval/labelling.py, ADR 0032): the blind packet,
Cohen's kappa, and marking labels reviewed. No network, no model.
"""

import csv
import importlib.util
import json
import math
import shutil
import sys
from collections import Counter
from pathlib import Path

import pytest

LABELLING_PATH = Path(__file__).parent / "eval" / "labelling.py"
_spec = importlib.util.spec_from_file_location("eval_labelling", LABELLING_PATH)
labelling = importlib.util.module_from_spec(_spec)
sys.modules["eval_labelling"] = labelling
_spec.loader.exec_module(labelling)

DATA = labelling.load()
CASES = {c["id"]: c for c in DATA["cases"]}


def pairs(counts):
    return [p for p, n in counts.items() for _ in range(n)]


# ── kappa ────────────────────────────────────────────────────────────────


def test_kappa_matches_the_textbook_example():
    # 50 items: both yes 20, A yes B no 5, A no B yes 10, both no 15
    # (observed 0.70, chance 0.50, kappa 0.40)
    ag = labelling.cohen_kappa(
        pairs(
            {
                ("APPROVE", "APPROVE"): 20,
                ("APPROVE", "REJECT"): 5,
                ("REJECT", "APPROVE"): 10,
                ("REJECT", "REJECT"): 15,
            }
        )
    )
    assert (ag.n, ag.observed, ag.expected) == (50, 0.7, 0.5)
    assert math.isclose(ag.kappa, 0.4)
    se = math.sqrt(0.7 * 0.3 / (50 * 0.5**2))
    assert math.isclose(ag.low, 0.4 - 1.96 * se) and math.isclose(
        ag.high, 0.4 + 1.96 * se
    )


def test_perfect_agreement_is_one_and_the_interval_stays_in_range():
    ag = labelling.cohen_kappa(
        pairs({("APPROVE", "APPROVE"): 3, ("REJECT", "REJECT"): 4})
    )
    assert ag.kappa == 1.0 and ag.high == 1.0 and ag.low == 1.0


def test_kappa_is_undefined_when_everyone_gives_one_label():
    ag = labelling.cohen_kappa(pairs({("REVIEW", "REVIEW"): 5}))
    assert ag.kappa is None and ag.observed == 1.0


def test_agreement_worse_than_chance_is_negative():
    ag = labelling.cohen_kappa(
        pairs({("APPROVE", "REJECT"): 3, ("REJECT", "APPROVE"): 3})
    )
    assert ag.kappa < 0 and labelling.strength(ag.kappa) == "poor"


@pytest.mark.parametrize(
    ("kappa", "word"),
    [
        (-0.1, "poor"),
        (0.1, "slight"),
        (0.3, "fair"),
        (0.5, "moderate"),
        (0.7, "substantial"),
        (0.81, "almost perfect"),
        (1.0, "almost perfect"),
    ],
)
def test_strength_follows_landis_and_koch(kappa, word):
    assert labelling.strength(kappa) == word


def test_no_shared_case_is_an_error():
    with pytest.raises(labelling.LabellingError, match="labelled by both"):
        labelling.cohen_kappa([])


# ── the sample and the packet ────────────────────────────────────────────


def test_the_sample_is_fixed_balanced_and_varied():
    chosen = labelling.sample(DATA["cases"], 20, 2026)
    assert [c["id"] for c in chosen] == [
        c["id"] for c in labelling.sample(DATA["cases"], 20, 2026)
    ]
    assert len({c["id"] for c in chosen}) == 20
    assert all(labelling.evidence(c) for c in chosen)
    count = Counter(c["expected_recommendation"] for c in chosen)
    assert count == {"APPROVE": 6, "REVIEW": 8, "REJECT": 6}
    for d in ("REVIEW", "REJECT"):  # spread over what the cases test
        kinds = {
            labelling.kind(c)
            for c in DATA["cases"]
            if c["expected_recommendation"] == d and labelling.evidence(c)
        }
        got = {labelling.kind(c) for c in chosen if c["expected_recommendation"] == d}
        assert len(got) == min(count[d], len(kinds)), d
    other = labelling.sample(DATA["cases"], 20, 7)
    assert {c["id"] for c in other} != {c["id"] for c in chosen}


def test_a_sample_larger_than_the_evidence_is_refused():
    with pytest.raises(labelling.LabellingError, match="only 88 cases"):
        labelling.sample(DATA["cases"], 89, 1)


def test_the_packet_is_blind(tmp_path):
    chosen = labelling.write_packet(tmp_path, 20, 2026, DATA)
    text = (tmp_path / "packet.md").read_text(encoding="utf-8")
    cases_part = text.split("\n## case-", 1)[1]
    assert not labelling.LEAK.search(cases_part)  # no decision word after the rubric
    for c in chosen:
        assert c["label_basis"][0] not in text  # the line that states the decision
        assert all(e in text for e in labelling.evidence(c))
        assert c["manual_notes"] not in text  # nor how the case was built
    with (tmp_path / "answers.csv").open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert [r["case_id"] for r in rows] == [
        c["id"] for c in chosen
    ]  # shuffled, not by id
    assert [r["case_id"] for r in rows] != sorted(r["case_id"] for r in rows)
    assert all(r["label"] == "" for r in rows)


def test_evidence_that_names_a_decision_is_refused(tmp_path):
    data = json.loads(json.dumps(DATA))
    for c in data["cases"]:
        if c.get("label_basis"):
            c["label_basis"].append("OFAC: the analyst would REJECT this. Source: x.")
    with pytest.raises(labelling.LabellingError, match="not blind"):
        labelling.write_packet(tmp_path, 20, 2026, data)


def test_the_committed_packet_matches_the_dataset(tmp_path):
    """Regenerate with make label-packet after a dataset change."""
    labelling.write_packet(tmp_path, 20, 2026, DATA)
    for name in ("packet.md", "answers.csv"):
        assert (labelling.OUT / name).read_text(encoding="utf-8") == (
            tmp_path / name
        ).read_text(encoding="utf-8"), f"{name} is stale: run make label-packet"


# ── sheets and agreement ─────────────────────────────────────────────────


def sheet(
    tmp_path, rows, name="anna.csv", columns=("case_id", "vendor", "label", "note")
):
    path = tmp_path / name
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(columns)
        w.writerows(rows)
    return path


def test_a_sheet_with_a_blank_wrong_or_repeated_label_is_refused(tmp_path):
    def read(rows):
        return labelling.read_sheet(sheet(tmp_path, rows), "label", labelling.DECISIONS)

    with pytest.raises(labelling.LabellingError, match="case-013 have no label"):
        read([["case-013", "Adobe", "", ""]])
    with pytest.raises(labelling.LabellingError, match=r"case-013 \('maybe'\)"):
        read([["case-013", "Adobe", "maybe", ""]])
    with pytest.raises(labelling.LabellingError, match="appear twice"):
        read(
            [["case-013", "Adobe", "APPROVE", ""], ["case-013", "Adobe", "REVIEW", ""]]
        )
    with pytest.raises(labelling.LabellingError, match="needs the columns"):
        labelling.read_sheet(
            sheet(tmp_path, [["x"]], columns=("id",)), "label", labelling.DECISIONS
        )
    assert (
        read([["case-013", "Adobe", " approve ", ""]])["case-013"]["label"] == "APPROVE"
    )


def test_the_report_names_every_disagreement_with_its_note(tmp_path):
    rows = [
        ["case-013", "Adobe", "APPROVE", ""],  # agrees
        ["case-032", "Sberbank", "REJECT", ""],  # agrees
        ["case-063", "Zoom", "REJECT", "FedRAMP is under another name; I missed it"],
    ]
    first = labelling.read_sheet(sheet(tmp_path, rows), "label", labelling.DECISIONS)
    report = labelling.agreement_report(
        first, labelling.dataset_sheet(CASES, first), ("anna", "dataset"), CASES
    )
    assert "**3 cases. Cohen's kappa" in report
    assert "**case-063** (Zoom Communications): anna REJECT, dataset REVIEW" in report
    assert "anna's note: FedRAMP is under another name; I missed it" in report
    assert "## Disagreements (1)" in report
    assert "| REJECT | 0 | 1 | 1 |" in report  # anna's REJECT row: 1 REVIEW, 1 REJECT


def test_two_sheets_compare_only_the_cases_both_labelled(tmp_path):
    a = labelling.read_sheet(
        sheet(
            tmp_path, [["case-013", "", "APPROVE", ""], ["case-014", "", "REVIEW", ""]]
        ),
        "label",
        labelling.DECISIONS,
    )
    b = labelling.read_sheet(
        sheet(tmp_path, [["case-013", "", "APPROVE", ""]], "ben.csv"),
        "label",
        labelling.DECISIONS,
    )
    report = labelling.agreement_report(a, b, ("anna", "ben"), CASES)
    assert (
        "**1 cases." in report and "Left out, labelled by one only: case-014." in report
    )


def test_a_case_not_in_the_dataset_is_refused(tmp_path):
    first = labelling.read_sheet(
        sheet(tmp_path, [["case-999", "", "REVIEW", ""]]), "label", labelling.DECISIONS
    )
    with pytest.raises(labelling.LabellingError, match="case-999"):
        labelling.agreement_report(first, first, ("a", "b"), CASES)


# ── review and apply ─────────────────────────────────────────────────────


@pytest.fixture
def golden(tmp_path):
    path = tmp_path / "golden_dataset.json"
    shutil.copy(labelling.GOLDEN, path)
    return path


def review_sheet(tmp_path, verdicts):
    out = tmp_path / "review.csv"
    labelling.write_review(out, DATA)
    with out.open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        r["verdict"] = verdicts.get(r["case_id"], "")
    rows = [r for r in rows if r["verdict"]]
    with out.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=labelling.REVIEW_COLUMNS)
        w.writeheader()
        w.writerows(rows)
    return out


def test_the_review_sheet_lists_every_draft_with_its_evidence(tmp_path):
    out = tmp_path / "review.csv"
    assert labelling.write_review(out, DATA) == 100
    with out.open(encoding="utf-8") as f:
        rows = {r["case_id"]: r for r in csv.DictReader(f)}
    assert rows["case-033"]["draft_label"] == "REJECT"
    assert "SDN #17013" in rows["case-033"]["evidence"]
    assert rows["case-001"]["evidence"]  # an original case: its ground-truth notes


def test_apply_marks_only_the_agreed_labels_reviewed(tmp_path, golden):
    before = golden.read_text(encoding="utf-8")
    sheet_path = review_sheet(
        tmp_path, {"case-001": "agree", "case-033": "Agree", "case-063": "disagree"}
    )
    agreed, disagreed = labelling.apply_review(sheet_path, golden)
    assert (agreed, disagreed) == (["case-001", "case-033"], ["case-063"])
    after = golden.read_text(encoding="utf-8")
    cases = {c["id"]: c for c in json.loads(after)["cases"]}
    assert {c for c, v in cases.items() if v["label_status"] == "reviewed"} == {
        "case-001",
        "case-033",
    }
    # Two lines changed, nothing else: the file keeps its layout
    changed = [
        (a, b)
        for a, b in zip(before.splitlines(), after.splitlines(), strict=True)
        if a != b
    ]
    assert len(changed) == 2
    assert all(
        '"label_status": "draft"' in a and '"label_status": "reviewed"' in b
        for a, b in changed
    )


def test_apply_refuses_a_sheet_written_for_other_labels(tmp_path, golden):
    sheet_path = review_sheet(tmp_path, {"case-033": "agree"})
    text = sheet_path.read_text(encoding="utf-8").replace(",REJECT,", ",REVIEW,")
    sheet_path.write_text(text, encoding="utf-8")
    before = golden.read_text(encoding="utf-8")
    with pytest.raises(
        labelling.LabellingError, match="changed since the sheet was written"
    ):
        labelling.apply_review(sheet_path, golden)
    assert golden.read_text(encoding="utf-8") == before


def test_apply_refuses_an_unknown_verdict(tmp_path, golden):
    sheet_path = review_sheet(tmp_path, {"case-033": "maybe"})
    with pytest.raises(
        labelling.LabellingError, match="verdict must be one of agree, disagree"
    ):
        labelling.apply_review(sheet_path, golden)


# ── command line ─────────────────────────────────────────────────────────


def test_the_command_line(tmp_path, capsys):
    assert labelling.main(["packet", "--out", str(tmp_path)]) == 0
    assert "20 cases (6 APPROVE, 8 REVIEW, 6 REJECT" in capsys.readouterr().out
    filled = tmp_path / "answers.csv"
    rows = list(csv.DictReader(filled.open(encoding="utf-8")))
    for r in rows:
        r["label"] = CASES[r["case_id"]]["expected_recommendation"]
    with filled.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=labelling.ANSWER_COLUMNS)
        w.writeheader()
        w.writerows(rows)
    assert labelling.main(["agreement", str(filled)]) == 0
    assert "Cohen's kappa 1.00" in capsys.readouterr().out
    assert labelling.main(["agreement", str(tmp_path / "missing.csv")]) == 1
    assert "not readable" in capsys.readouterr().err
