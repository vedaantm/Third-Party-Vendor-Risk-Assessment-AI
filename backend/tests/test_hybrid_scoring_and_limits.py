"""
Phase 3 items 5-9 (ADR 0048): computed financial and compliance scores, the
grounding check, the safe-default guard, personal data redaction, the page
budget and the yfinance deadline. Pure Python: no model, no network.
"""

import asyncio
import importlib.util
import sys
import time
from pathlib import Path

import pytest

from app.agents.meta_agent import run_meta_agent
from app.guardrails import grounding, pii
from app.scoring import compliance, financial
from app.services.certs.fetch import Fetcher
from app.services.deadline import DeadlineExceeded, call_with_deadline

HEALTHY = {
    "industry": "Software - Infrastructure",
    "current_ratio": 1.8,
    "debt_equity_ratio": 0.1,
    "interest_coverage": 40.0,
    "net_margin": 35.0,
    "revenue_growth": 15.0,
}


# ── Financial sub-scores ──────────────────────────────────


def test_the_same_figures_give_bit_identical_sub_scores():
    assert financial.compute(dict(HEALTHY)) == financial.compute(dict(HEALTHY))
    assert financial.compute(HEALTHY).confidence == 0.95


def test_weaker_figures_score_lower_and_missing_data_is_neutral():
    weak = {
        **HEALTHY,
        "current_ratio": 0.6,
        "debt_equity_ratio": 4.0,
        "net_margin": -5.0,
    }
    strong = financial.apply_adjustments(financial.compute(HEALTHY), [])["score"]
    assert financial.apply_adjustments(financial.compute(weak), [])["score"] < strong
    empty = financial.compute({})
    assert financial.apply_adjustments(empty, [])["score"] == 50.0
    assert empty.confidence == 0.2


def test_adjustments_are_capped_and_need_a_reason():
    computed = financial.compute(HEALTHY)
    base = computed.points("liquidity")
    why = "The current ratio excludes a one-off cash build from the bond issue"
    out = financial.apply_adjustments(
        computed,
        [
            {"sub_score": "liquidity", "points": -8, "justification": why},
            {"sub_score": "liquidity", "points": -8, "justification": why},
            {"sub_score": "solvency", "points": 5, "justification": "fine"},
        ],
    )
    assert out["sub_scores"]["liquidity"]["adjustment"] == max(-10.0, -base)
    assert out["sub_scores"]["solvency"]["adjustment"] == 0.0
    assert len(out["refused_adjustments"]) == 1


def test_confidence_follows_the_prompts_rules():
    two = {"current_ratio": 1.8, "net_margin": 20.0}
    assert financial.compute(two).confidence < 0.5  # fewer than three: low
    assert financial.compute({**HEALTHY, "debt_equity_ratio": 3.5}).confidence < 0.85


def test_numeric_red_flags():
    flags = financial.red_flags({**HEALTHY, "ebitda": -1.0, "debt_equity_ratio": 5.0})
    assert "Negative EBITDA" in flags and any("Debt/equity" in f for f in flags)


# ── Compliance score ──────────────────────────────────────


def test_compliance_follows_the_evidence_tiers():
    data = {"certifications_found": ["SOC2_Type2"], "ofac_status": "clear"}
    verified = compliance.score(
        {**data, "certification_evidence_tiers": {"SOC2_Type2": "VERIFIED_REGISTRY"}},
        ["SOC2_Type2"],
    )
    claimed = compliance.score(
        {
            **data,
            "certification_evidence_tiers": {
                "SOC2_Type2": "SELF_REPORTED_UNVERIFIABLE"
            },
        },
        ["SOC2_Type2"],
    )
    assert verified["score"] > claimed["score"]
    match = compliance.score({**data, "ofac_status": "match"}, ["SOC2_Type2"])
    assert match["score"] <= compliance.MATCH_CAP


# ── Grounding ─────────────────────────────────────────────


def test_an_invented_figure_or_source_fails_the_check():
    shown = "current_ratio: 1.8\nnet_margin: 35.0"
    data = {"current_ratio": 1.8, "net_margin": 35.0}
    assert not grounding.check(
        "Current ratio 1.8 and margin 35% [vendor data].", shown, data
    ).failed
    bad = grounding.check(
        "Margin was 61.4% [Amazon Sustainability Report 2023].", shown, data
    )
    assert bad.failed and bad.red_flag().startswith(grounding.RED_FLAG)


# ── Safe defaults ─────────────────────────────────────────


def _state(**financial_extra):
    state = {"vendor_name": "TestCo", "compliance_data": {"ofac_status": "clear"}}
    for name in ("financial", "compliance", "operational", "reputation", "strategic"):
        state[f"{name}_output"] = {
            "score": 80.0,
            "explanation": "fine",
            "evidence": [],
            "confidence": 0.97,
            "red_flags": [],
        }
    state["financial_output"].update(financial_extra)
    return state


def test_an_ungrounded_analysis_cannot_auto_approve():
    assert asyncio.run(run_meta_agent(_state()))["final_recommendation"] == "APPROVE"
    result = asyncio.run(run_meta_agent(_state(grounding={"failed": True})))
    assert result["final_recommendation"] == "REVIEW"
    assert result["ungrounded_agents"] == ["financial"]
    assert "ungrounded analysis" in result["decision_reason"]


# ── Personal data ─────────────────────────────────────────


def test_names_emails_and_phones_are_redacted_but_labels_and_firms_kept():
    text = (
        "Signed by John Smith, CPA (john.smith@example.com, +1 212-555-0187) "
        "of Ernst & Young LLP.\nExpiry date: 2028-03-14"
    )
    out = pii.redact_pages([text])
    redacted = out.pages[0]
    assert "John Smith" not in redacted and "john.smith@example.com" not in redacted
    assert "555-0187" not in redacted
    assert "Ernst & Young LLP" in redacted and "Expiry date: 2028-03-14" in redacted
    assert out.as_dict()["counts"]["EMAIL_ADDRESS"] == 1


def test_redaction_off_leaves_the_pages(monkeypatch):
    monkeypatch.setattr(pii.settings, "pii_redaction", "off")
    assert pii.redact_pages(["John Smith"]).as_dict() == {"status": "off", "counts": {}}


# ── Cost limits ───────────────────────────────────────────


def test_the_page_budget_stops_fetching(monkeypatch):
    asked: list[str] = []

    async def fetch(self, url):
        asked.append(url)

    monkeypatch.setattr(Fetcher, "fetch", fetch)

    async def go():
        async with Fetcher(max_pages=3) as f:
            await f.fetch_many([f"https://a.example/{i}" for i in range(2)])
            await f.fetch_many([f"https://b.example/{i}" for i in range(5)])

    asyncio.run(go())
    assert len(asked) == 3


def test_a_slow_call_misses_its_deadline():
    assert call_with_deadline(lambda: 7, seconds=1) == 7
    with pytest.raises(DeadlineExceeded):
        call_with_deadline(lambda: time.sleep(0.5), seconds=0.05)


# ── The eval metric ───────────────────────────────────────


def _metrics():
    path = Path(__file__).parent / "eval" / "metrics.py"
    if "eval_metrics_t" not in sys.modules:
        spec = importlib.util.spec_from_file_location("eval_metrics_t", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules["eval_metrics_t"] = module
        spec.loader.exec_module(module)
    return sys.modules["eval_metrics_t"]


def test_grounding_failure_rate_is_reported():
    records = [
        {
            "agent_results": {
                "financial": {"grounding": {"failed": True}},
                "strategic": None,
            }
        },
        {
            "agent_results": {
                "financial": {"grounding": {"failed": False}},
                "compliance": {},
            }
        },
    ]
    out = _metrics().grounding(records)
    assert out == {"checked": 2, "failure_rate": 0.5, "by_agent": {"financial": 0.5}}
