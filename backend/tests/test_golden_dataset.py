"""
The golden dataset's shape (ADR 0030): what every label must carry so a
person can check it, and the coverage the metrics' gates rely on.
"""

import json
from collections import Counter
from pathlib import Path

import pytest

GOLDEN = Path(__file__).parent / "eval" / "golden_dataset.json"
DATA = json.loads(GOLDEN.read_text(encoding="utf-8"))
CASES = DATA["cases"]
DECISIONS = ("APPROVE", "REVIEW", "REJECT")
SOURCES = (
    "FedRAMP:",
    "CSA STAR:",
    "OFAC:",
    "Financials:",
    "Going concern:",
    "Identity:",
)


def by_id(case_id):
    return next(c for c in CASES if c["id"] == case_id)


def test_the_set_has_a_hundred_cases_numbered_in_order():
    assert [c["id"] for c in CASES] == [f"case-{n:03d}" for n in range(1, 101)]


def test_no_company_is_evaluated_twice():
    names = Counter(c["vendor_name"] for c in CASES)
    assert [n for n, k in names.items() if k > 1] == []
    ids = Counter(c["vendor_identity"]["company_id"] for c in CASES)
    assert [i for i, k in ids.items() if i and k > 1] == []


def test_every_decision_is_covered_enough_for_its_metric():
    count = Counter(c["expected_recommendation"] for c in CASES)
    assert set(count) == set(DECISIONS)
    assert count["APPROVE"] >= 5, "false-APPROVE needs real APPROVE cases to contrast"
    assert count["REJECT"] >= 20, "false APPROVE on REJECT cases is a gate"
    assert sum(not c["expected_sanctions_clear"] for c in CASES) >= 10, (
        "OFAC recall is a gate"
    )


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
def test_every_label_says_whether_a_person_checked_it(case):
    assert case["expected_recommendation"] in DECISIONS
    assert case["label_status"] in ("draft", "reviewed")


NEW = [c for c in CASES if int(c["id"][5:]) > 12]


@pytest.mark.parametrize("case", NEW, ids=lambda c: c["id"])
def test_a_new_label_shows_the_rule_and_the_evidence_it_rests_on(case):
    rule, *evidence = case["label_basis"]
    assert rule.startswith(f"Rubric v2: {case['expected_recommendation']}."), rule
    assert evidence, "a label with no evidence cannot be checked"
    for line in evidence:
        assert line.startswith(SOURCES), line
        # Each line names where it came from; a date makes it re-checkable.
        assert (
            "Source:" in line
            or "SEC EDGAR" in line
            or line.startswith(("Financials: none", "Identity:"))
        ), line
    assert case["expected_recommendation"].lower() in case["tags"]


@pytest.mark.parametrize("case", NEW, ids=lambda c: c["id"])
def test_a_new_label_follows_rubric_v2(case):
    tags, decision = set(case["tags"]), case["expected_recommendation"]
    sanctioned = "ofac-sdn" in tags
    assert case["expected_sanctions_clear"] is not sanctioned
    if sanctioned or "going-concern" in tags or "dealbreaker" in tags:
        assert decision == "REJECT"
    if decision == "APPROVE":
        assert {"fedramp", "csa-l2", "strong-financials"} <= tags
        assert case["expected_composite_score_range"] == [70, 100]
    else:
        assert case["expected_composite_score_range"] is None
    if {
        "private",
        "going-concern-near-miss",
        "ofac-false-alarm",
        "fedramp-name-variant",
    } & tags:
        assert decision != "REJECT" or "dealbreaker" in tags


def test_the_government_buyer_is_a_full_client_profile_with_the_fedramp_dealbreaker():
    default = DATA["_metadata"]["default_client_profile"]
    gov = [c for c in CASES if "client_profile" in c]
    assert gov and all("government-buyer" in c["tags"] for c in gov)
    for c in gov:
        assert set(c["client_profile"]) == set(default)
        assert "no FedRAMP authorization" in c["client_profile"]["dealbreakers"]
        # The dealbreaker decides REJECT exactly when no certified offering exists.
        certified = any("is FedRAMP Certified" in line for line in c["label_basis"])
        assert certified is not ("no-fedramp" in c["tags"]), c["id"]
        assert (c["expected_recommendation"] == "REJECT") is not certified, c["id"]


def test_the_scaffold_fields_are_on_every_case():
    """tests/eval/ragas_eval.py reads these until Phase 2b replaces it."""
    for c in CASES:
        for key in ("ragas_question", "ragas_ground_truth", "ground_truth_compliance"):
            assert isinstance(c[key], str) and c[key], (c["id"], key)


def test_a_sanctioned_case_names_its_sdn_entry():
    for c in CASES:
        if not c["expected_sanctions_clear"]:
            assert any("SDN #" in line for line in c["label_basis"]), c["id"]
    assert "SDN #17013" in " ".join(by_id("case-033")["label_basis"])  # VTB Bank
