"""
Specialist agents: each produces valid structured output, unusable output
raises instead of scoring 0, and prompts carry the right data.

The LLM is replaced by FakeLLM via app.agents.base_agent.get_llm, so each
agent's real code path (reasoning pass → scoring pass → parse/validate) runs
without calling Groq. Live tests call Groq for real.
"""

import hashlib
import json
import asyncio
import copy
from types import SimpleNamespace

import pytest
import vendors
from langchain_core.messages import SystemMessage

from app.agents import base_agent
from app.agents.base_agent import AgentOutputError, parse_agent_output
from app.agents.compliance_agent import (
    ComplianceAgent, get_required_certs, run_compliance_agent,
)
from app.agents.financial_agent import FinancialAgent, run_financial_agent
from app.agents.operational_agent import run_operational_agent
from app.agents.reputation_agent import run_reputation_agent
from app.agents.strategic_agent import run_strategic_agent
from app.prompts import load_prompt

REASONING = "Liquidity is strong [Yahoo Finance / yfinance]. Verdict: low risk."
VALID_JSON = (
    '{"score": 78, "explanation": "Healthy", "evidence": ["current ratio 1.8"], '
    '"confidence": 0.88, "red_flags": []}'
)


class FakeLLM:
    """
    Answers the reasoning pass (no SystemMessage) and the scoring pass.

    scoring_reply / scoring_error / reasoning_reply may be lists: one entry
    per call, the last repeating, to script a cut-off followed by a retry.
    """

    def __init__(self, scoring_reply=VALID_JSON, scoring_error=None, finish_reason="stop",
                 reasoning_reply=REASONING, max_tokens=1000):
        self.scoring_replies = _script(scoring_reply)
        self.scoring_errors = _script(scoring_error)
        self.finish_reasons = _script(finish_reason)
        self.reasoning_replies = _script(reasoning_reply)
        self.max_tokens = max_tokens
        self.calls = []
        self.structured_requests = []   # (schema, method, include_raw, strict)
        self.copies = []                # model_copy updates, in order

    @property
    def scoring_reply(self):
        return self.scoring_replies[0]

    @scoring_reply.setter
    def scoring_reply(self, value):
        self.scoring_replies = _script(value)

    @property
    def scoring_error(self):
        return self.scoring_errors[0]

    @scoring_error.setter
    def scoring_error(self, value):
        self.scoring_errors = _script(value)

    def model_copy(self, update):
        """Like pydantic's: the retry with more room is recorded, same answers."""
        self.copies.append(update)
        self.max_tokens = update.get("max_tokens", self.max_tokens)
        return self

    def with_structured_output(self, schema, *, method, include_raw, strict=None):
        """Like LangChain's include_raw mode: parse failures come back, not raised."""
        self.structured_requests.append((schema, method, include_raw, strict))
        llm = self

        class Structured:
            async def ainvoke(self, messages):
                raw = await llm.ainvoke(messages)
                try:
                    return {"raw": raw, "parsed": schema.model_validate_json(raw.content),
                            "parsing_error": None}
                except ValueError as e:   # pydantic ValidationError
                    return {"raw": raw, "parsed": None, "parsing_error": e}

        return Structured()

    async def ainvoke(self, messages):
        self.calls.append(messages)
        if isinstance(messages[0], SystemMessage):
            n = len(self.scoring_messages_all) - 1
            error = _nth(self.scoring_errors, n)
            if error:
                raise error
            return SimpleNamespace(content=_nth(self.scoring_replies, n),
                                   response_metadata={"finish_reason": _nth(self.finish_reasons, n)})
        n = sum(1 for m in self.calls if not isinstance(m[0], SystemMessage)) - 1
        return SimpleNamespace(content=_nth(self.reasoning_replies, n),
                               response_metadata={"finish_reason": "stop"})

    @property
    def scoring_messages_all(self):
        return [m for m in self.calls if isinstance(m[0], SystemMessage)]

    @property
    def scoring_messages(self):
        return self.scoring_messages_all[0]


def _script(value):
    return value if isinstance(value, list) else [value]


def _nth(script, n):
    return script[min(n, len(script) - 1)]


@pytest.fixture
def fake_llm(monkeypatch):
    """Every LLM the agents construct is this one FakeLLM instance."""
    llm = FakeLLM()
    monkeypatch.setattr(base_agent, "get_llm", lambda **kwargs: llm)
    return llm


CLIENT_PROFILE = {
    "company_name": "Acme Manufacturing Corp", "industry": "Manufacturing",
    "contract_value": 5_000_000, "contract_years": 3, "risk_appetite": "medium",
    "priorities": ["cloud infrastructure", "24/7 enterprise support"],
    "dealbreakers": ["no SOC2 certification", "active OFAC sanctions"],
    "nice_to_have": ["ISO27001 certified"],
}


def make_state():
    return {
        "vendor_name": "TestCo",
        "financial_data": {
            "net_margin": 13.9, "current_ratio": 1.8, "debt_equity_ratio": 0.1,
            "industry": "Software", "_sources": {"net_margin": "Yahoo Finance / yfinance"},
        },
        "compliance_data": {
            "industry": "Software",
            "certifications_found": ["SOC2_Type2", "ISO27001"],
            "certification_evidence_tiers": {"SOC2_Type2": "VERIFIED_REGISTRY",
                                             "ISO27001": "CORROBORATED"},
            "regulatory_frameworks_disclosed": ["GDPR"],
            "ofac_status": "clear", "ofac_clear": True,
            "news_red_flags": [],
            "recent_news": [{"source": "Reuters", "title": "TestCo wins NASA contract",
                             "snippet": "Multi-year deal", "date": ""}],
        },
        "operational_data": {"vendor_name": "TestCo", "industry": "Software",
                             "company_size": "large", "ebitda": 2_000_000_000},
        "reputation_data": {"vendor_name": "TestCo", "industry": "Software",
                            "certifications": ["SOC2_Type2"], "news_red_flags": []},
        "strategic_data": {"vendor_name": "TestCo", "industry": "Software",
                           "certifications": ["SOC2_Type2"],
                           "client_profile": CLIENT_PROFILE},
    }


AGENT_CASES = [
    ("financial",   run_financial_agent,   load_prompt("financial_system", 2).text),
    ("compliance",  run_compliance_agent,  load_prompt("compliance_system", 1).text),
    ("operational", run_operational_agent, load_prompt("operational_system", 1).text),
    ("reputation",  run_reputation_agent,  load_prompt("reputation_system", 1).text),
    ("strategic",   run_strategic_agent,   load_prompt("strategic_system", 1).text),
]
AGENT_IDS = [c[0] for c in AGENT_CASES]


# ── Each agent produces valid structured output ───────────

@pytest.mark.parametrize("name, run_agent, system_prompt", AGENT_CASES, ids=AGENT_IDS)
def test_agent_returns_validated_structured_output(fake_llm, name, run_agent, system_prompt):
    result = asyncio.run(run_agent(make_state()))
    # Financial and compliance scores are computed (ADR 0048); the model's is kept
    assert result.get("llm_score", result["score"]) == 78.0
    assert isinstance(result["score"], float)
    assert result.get("llm_confidence", result["confidence"]) == 0.88
    assert result["evidence"] == ["current ratio 1.8"]
    assert result["red_flags"] == []
    assert result["explanation"] == "Healthy"
    assert result["reasoning"] == REASONING


@pytest.mark.parametrize("name, run_agent, system_prompt", AGENT_CASES, ids=AGENT_IDS)
def test_agent_makes_reasoning_then_scoring_call(fake_llm, name, run_agent, system_prompt):
    asyncio.run(run_agent(make_state()))
    assert len(fake_llm.calls) == 2
    reasoning_msgs, scoring_msgs = fake_llm.calls
    assert "TestCo" in reasoning_msgs[0].content
    assert f"{name.upper()} ANALYSIS" in reasoning_msgs[0].content
    assert scoring_msgs[0].content == system_prompt
    assert "TestCo" in scoring_msgs[1].content


@pytest.mark.parametrize("name, run_agent, system_prompt", AGENT_CASES, ids=AGENT_IDS)
def test_agent_output_names_the_prompt_versions_it_was_built_from(
    fake_llm, name, run_agent, system_prompt
):
    result = asyncio.run(run_agent(make_state()))
    assert f"{name}_system.v{2 if name == 'financial' else 1}" in result["prompts"]
    assert "agent_analysis.v2" in result["prompts"]
    assert "vendor_content.v1" in result["prompts"]
    scoring = {
        "financial": "financial_scoring.v1",
        "operational": "agent_scoring.v1",
        "reputation": "reputation_scoring.v2",
    }.get(name, f"{name}_scoring.v1")
    assert scoring in result["prompts"]


def test_reasoning_prompt_cites_sources_and_hides_private_keys(fake_llm):
    asyncio.run(run_financial_agent(make_state()))
    prompt = fake_llm.calls[0][0].content
    assert "net_margin: Yahoo Finance / yfinance" in prompt
    assert '"_sources"' not in prompt


@pytest.mark.parametrize("name, run_agent, system_prompt", AGENT_CASES, ids=AGENT_IDS)
@pytest.mark.parametrize("bad_reply", [
    "", "I cannot evaluate this vendor.", '{"score": 120, "confidence": 0.9}',
    '{"score": 70, "confidence": 70}',
])
def test_agent_raises_on_unusable_output(fake_llm, name, run_agent, system_prompt, bad_reply):
    fake_llm.scoring_reply = bad_reply
    with pytest.raises(AgentOutputError):
        asyncio.run(run_agent(make_state()))


@pytest.mark.parametrize("name, run_agent, system_prompt", AGENT_CASES, ids=AGENT_IDS)
def test_agent_propagates_rate_limit_errors_for_retry(fake_llm, name, run_agent, system_prompt):
    fake_llm.scoring_error = RuntimeError("Error code: 429 - rate_limit_exceeded, try again in 1.2s")
    with pytest.raises(RuntimeError, match="429"):
        asyncio.run(run_agent(make_state()))


def test_agent_uses_two_llms_with_separate_token_budgets(monkeypatch):
    """Room for hidden reasoning in both; the scoring step reasons at low effort."""
    built = []
    monkeypatch.setattr(base_agent, "get_llm", lambda **kw: built.append(kw) or FakeLLM())
    FinancialAgent()
    assert [(kw["max_tokens"], kw.get("reasoning_effort")) for kw in built] == [
        (2500, None), (2000, "low")]
    assert {kw["model_id"] for kw in built} == {"openai/gpt-oss-120b"}


def test_agent_builds_its_llms_on_the_task_model(monkeypatch):
    """using_model (the fallback, ADR 0019) reaches the agent's LLMs and its result."""
    from app.llm.config import using_model
    built = []
    monkeypatch.setattr(base_agent, "get_llm", lambda **kw: built.append(kw) or FakeLLM())
    with using_model("openai/gpt-oss-20b"):
        result = asyncio.run(FinancialAgent().run(make_state()))
    assert {kw["model_id"] for kw in built} == {"openai/gpt-oss-20b"}
    assert result["model"] == "openai/gpt-oss-20b"


def test_agent_result_names_its_model(fake_llm):
    assert asyncio.run(FinancialAgent().run(make_state()))["model"] == "openai/gpt-oss-120b"


def test_empty_analysis_is_retried_with_more_room(fake_llm):
    fake_llm.reasoning_replies = ["", REASONING]
    result = asyncio.run(FinancialAgent().run(make_state()))
    assert result["reasoning"] == REASONING and result["llm_score"] == 78.0
    assert fake_llm.copies == [{"max_tokens": 2000, "reasoning_effort": "low"}]


@pytest.mark.parametrize("reply", ["", "   \n"])
def test_analysis_empty_twice_fails_the_agent(fake_llm, reply):
    """Never score on an empty analysis: the agent fails, no scoring call is made."""
    fake_llm.reasoning_replies = [reply]
    with pytest.raises(AgentOutputError, match="analysis step returned no text"):
        asyncio.run(FinancialAgent().run(make_state()))
    assert fake_llm.scoring_messages_all == []


# ── Output parsing and validation ─────────────────────────

def test_parses_json_inside_code_fence_with_preamble():
    raw = 'Here you go:\n```json\n{"score": 55.5, "confidence": 0.6}\n```'
    result = parse_agent_output(raw)
    assert result["score"] == 55.5
    assert result["evidence"] == [] and result["red_flags"] == []


def test_string_red_flag_is_wrapped_in_list():
    result = parse_agent_output('{"score": 50, "confidence": 0.5, "red_flags": "D/E above 3"}')
    assert result["red_flags"] == ["D/E above 3"]


def test_extra_fields_are_preserved():
    result = parse_agent_output(
        '{"score": 50, "confidence": 0.5, "dealbreakers_triggered": ["x"], "news_sentiment": "MIXED"}'
    )
    assert result["dealbreakers_triggered"] == ["x"]
    assert result["news_sentiment"] == "MIXED"


@pytest.mark.parametrize("raw", ["", "   ", "I cannot score this vendor.", "[1, 2, 3]"])
def test_unusable_output_raises_instead_of_scoring_zero(raw):
    with pytest.raises(AgentOutputError):
        parse_agent_output(raw)


@pytest.mark.parametrize("raw", [
    '{"score": 150, "confidence": 0.9}',
    '{"score": -5, "confidence": 0.9}',
    '{"score": 80, "confidence": 85}',
    '{"score": true, "confidence": 0.9}',
    '{"score": "80", "confidence": 0.9}',
    '{"score": NaN, "confidence": 0.9}',
    '{"score": 80}',
    '{"confidence": 0.9}',
    '{"score": 80, "confidence": 0.9, "red_flags": {"a": 1}}',
])
def test_invalid_fields_raise(raw):
    with pytest.raises(AgentOutputError):
        parse_agent_output(raw)


@pytest.mark.parametrize("raw", ['{"score": 0, "confidence": 0}', '{"score": 100, "confidence": 1}'])
def test_boundary_values_are_valid(raw):
    parse_agent_output(raw)


def test_truncated_json_with_score_and_confidence_is_salvaged_and_flagged():
    raw = '{"score": 68, "confidence": 0.7, "explanation": "Healthy margins and low leverage", "red_flags": ["Neg'
    result = parse_agent_output(raw)
    assert (result["score"], result["confidence"], result["truncated"]) == (68.0, 0.7, True)
    assert result["explanation"] == "Healthy margins and low leverage"
    assert any("truncated" in f for f in result["red_flags"])


def test_truncated_json_without_confidence_raises():
    with pytest.raises(AgentOutputError):
        parse_agent_output('{"score": 68, "explanation": "Healthy margins and')


def test_truncated_json_with_out_of_range_score_raises():
    with pytest.raises(AgentOutputError):
        parse_agent_output('{"score": 680, "confidence": 0.7, "explanation": "Healthy margins and')


# ── Compliance agent ──────────────────────────────────────

@pytest.mark.parametrize("industry, expected", [
    ("Software", ["SOC2_Type2"]),
    ("Software - Application", ["SOC2_Type2"]),
    ("IT Services", ["SOC2_Type2"]),
    ("Cybersecurity", ["SOC2_Type2", "ISO27001"]),
    ("Financial Services", ["SOC1", "SOC2_Type2"]),
    ("Healthcare", ["SOC2_Type2"]),
    ("Manufacturing", ["ISO9001", "ISO14001"]),
    ("Underwater Basket Weaving", ["ISO9001"]),
    ("", ["ISO9001"]),
    (None, ["ISO9001"]),
])
def test_required_certs_by_industry(industry, expected):
    assert get_required_certs(industry) == expected


def test_required_cert_map_never_lists_regulations():
    from app.agents.compliance_agent import INDUSTRY_CERT_MAP
    regulations = {"GDPR", "CCPA", "SOX", "FCPA", "HIPAA"}
    for required in INDUSTRY_CERT_MAP.values():
        assert not regulations & set(required)


def compliance_prompt(**data):
    base = {"industry": "Software", "ofac_status": "clear"}
    return ComplianceAgent()._build_user_prompt("TestCo", {**base, **data}, "Verdict: fine")


def test_compliance_prompt_satisfied_and_missing_split():
    prompt = compliance_prompt(
        industry="Financial Services",
        certifications_found=["SOC2_Type2"],
        certification_evidence_tiers={"SOC2_Type2": "VERIFIED_REGISTRY"},
    )
    assert "Satisfied: ['SOC2_Type2']" in prompt
    assert "Missing:   ['SOC1']" in prompt
    assert "  - SOC2_Type2 [VERIFIED_REGISTRY]" in prompt


def test_compliance_prompt_never_lists_regulations_as_missing():
    prompt = compliance_prompt(certifications_found=[], regulatory_frameworks_disclosed=["GDPR", "CCPA"])
    missing_line = next(l for l in prompt.splitlines() if l.strip().startswith("Missing:"))
    assert "GDPR" not in missing_line and "CCPA" not in missing_line
    assert "['GDPR', 'CCPA']" in prompt   # shown under regulatory frameworks


def test_compliance_prompt_cert_without_tier_defaults_to_corroborated():
    assert "  - ISO27001 [CORROBORATED]" in compliance_prompt(certifications_found=["ISO27001"])


def test_compliance_prompt_uses_verdict_line_from_reasoning():
    prompt = ComplianceAgent()._build_user_prompt(
        "TestCo", {"industry": "Software"}, "Line one.\n**Verdict:** acceptable risk\nTrailing"
    )
    assert "Your analysis conclusion: Verdict: acceptable risk" in prompt


@pytest.mark.parametrize("status, expected_text, expected_json", [
    ("clear", "CLEAR", '"sanctions_clear": true'),
    ("match", "MATCH", '"sanctions_clear": false'),
    ("possible_match", "POSSIBLE MATCH", '"sanctions_clear": null'),
    ("unavailable", "NOT COMPLETED", '"sanctions_clear": null'),
    (None, "NOT COMPLETED", '"sanctions_clear": null'),
    ("something-new", "NOT COMPLETED", '"sanctions_clear": null'),
])
def test_compliance_prompt_shows_ofac_status(status, expected_text, expected_json):
    prompt = compliance_prompt(ofac_status=status)
    assert f"OFAC screening: {expected_text}" in prompt
    assert f'{expected_json}, "certifications_valid"' in prompt


def test_compliance_prompt_possible_match_wording_covers_exact_generic_matches():
    line = next(l for l in compliance_prompt(ofac_status="possible_match").splitlines()
                if l.startswith("OFAC screening:"))
    assert "overlaps OFAC SDN entries" in line
    assert "too short or generic to confirm" in line
    assert "Do NOT apply the automatic override" in line


def test_compliance_prompt_missing_ofac_status_is_not_clear():
    prompt = ComplianceAgent()._build_user_prompt("TestCo", {"industry": "Software"}, "Verdict: fine")
    assert "OFAC screening: NOT COMPLETED" in prompt


# ── Strategic and reputation agents ───────────────────────

def test_strategic_prompt_lists_client_priorities_dealbreakers_and_contract(fake_llm):
    asyncio.run(run_strategic_agent(make_state()))
    prompt = fake_llm.scoring_messages[1].content
    for item in CLIENT_PROFILE["priorities"] + CLIENT_PROFILE["dealbreakers"] + CLIENT_PROFILE["nice_to_have"]:
        assert f"- {item}" in prompt
    assert "CLIENT: Acme Manufacturing Corp" in prompt
    assert "$5,000,000 over 3 years" in prompt


def test_reputation_prompt_lists_its_news(fake_llm):
    state = make_state()
    state["reputation_data"]["recent_news"] = state["compliance_data"]["recent_news"]
    asyncio.run(run_reputation_agent(state))
    prompt = fake_llm.scoring_messages[1].content
    assert (
        '<vendor_content kind="news" source="Reuters"' in prompt
        and "TestCo wins NASA contract\nMulti-year deal\n</vendor_content>" in prompt
    )


def test_reputation_prompt_without_news_says_so(fake_llm):
    state = make_state()
    state["reputation_data"]["recent_news"] = []
    asyncio.run(run_reputation_agent(state))
    assert "No news articles found." in fake_llm.scoring_messages[1].content


def test_reputation_agent_does_not_change_its_input(fake_llm):
    # Its input is built in one place (pipeline._state), so the
    # faithfulness judge can rebuild it exactly (ADR 0033)
    state = make_state()
    before = copy.deepcopy(state)
    asyncio.run(run_reputation_agent(state))
    assert state["reputation_data"] == before["reputation_data"]


def test_financial_prompt_includes_only_key_numeric_fields(fake_llm):
    state = make_state()
    state["financial_data"]["some_internal_blob"] = "x" * 50
    asyncio.run(run_financial_agent(state))
    prompt = fake_llm.scoring_messages[1].content
    assert '"net_margin": 13.9' in prompt
    assert "some_internal_blob" not in prompt


# ── Financial agent: missing credit rating ────────────────
# The Yahoo credit scrape was removed in commit 1, so credit_rating is now
# usually absent. It must reach the agent as "not provided" — never as a
# null, "N/A" or invented value.

def fake_yfinance(info):
    ticker = SimpleNamespace(info=info, financials=None)
    return SimpleNamespace(Ticker=lambda symbol: ticker)


@pytest.mark.parametrize("info_extra", [{}, {"creditRating": None}])
def test_scraper_drops_missing_credit_rating(monkeypatch, info_extra):
    from app.services import scraper
    info = {"longName": "Okta, Inc.", "industry": "Software—Application",
            "currentRatio": 1.8, "profitMargins": 0.139, **info_extra}
    monkeypatch.setattr(scraper, "yf", fake_yfinance(info))
    data = scraper._scrape_yfinance(vendors.OKTA)
    assert "credit_rating" not in data
    assert data["current_ratio"] == 1.8 and data["net_margin"] == 13.9


def test_scraper_keeps_real_credit_rating(monkeypatch):
    from app.services import scraper
    info = {"longName": "Okta, Inc.", "creditRating": "BBB+"}
    monkeypatch.setattr(scraper, "yf", fake_yfinance(info))
    assert scraper._scrape_yfinance(vendors.OKTA)["credit_rating"] == "BBB+"


def test_financial_agent_without_credit_rating(fake_llm):
    state = make_state()
    assert "credit_rating" not in state["financial_data"]
    result = asyncio.run(run_financial_agent(state))
    assert 0 <= result["score"] <= 100
    reasoning_prompt = fake_llm.calls[0][0].content
    scoring_prompt = fake_llm.scoring_messages[1].content
    assert "credit_rating" not in reasoning_prompt
    assert "credit_rating" not in scoring_prompt
    assert "N/A" not in scoring_prompt


def test_financial_scoring_prompt_omits_explicit_none_credit_rating(fake_llm):
    state = make_state()
    state["financial_data"]["credit_rating"] = None
    asyncio.run(run_financial_agent(state))
    assert "credit_rating" not in fake_llm.scoring_messages[1].content


def test_financial_scoring_prompt_includes_real_credit_rating(fake_llm):
    state = make_state()
    state["financial_data"]["credit_rating"] = "A+"
    asyncio.run(run_financial_agent(state))
    assert '"credit_rating": "A+"' in fake_llm.scoring_messages[1].content


# ── Live: real Groq calls ─────────────────────────────────

@pytest.mark.live
@pytest.mark.parametrize("name, run_agent, system_prompt", AGENT_CASES, ids=AGENT_IDS)
def test_live_agent_output_passes_validation(real_groq_key, name, run_agent, system_prompt):
    result = asyncio.run(run_agent(make_state()))
    assert 0 <= result["score"] <= 100
    assert 0 <= result["confidence"] <= 1
    assert isinstance(result["red_flags"], list)


# ── The exact requests (ADR 0029) ─────────────────────────
# The sha256 of everything each agent sends the model for make_state(), with
# the compliance agent once per OFAC status. Moving the prompts into
# app/prompts/ left these unchanged. A new value here means the model is
# asked differently, by a new prompt version or by code that formats the
# data: treat it as a prompt change (CLAUDE.md: make eval-smoke).
# Fencing outside text (ADR 0045) changed the compliance and reputation
# requests on purpose; the other three are unchanged, byte for byte.
# Hybrid scoring (ADR 0048) changed the financial request on purpose:
# financial_system.v2, financial_scoring.v1 and the computed sub-scores.

REQUEST_SHA256 = {
    "financial":
        "c57ed47d5dd1bd29164f4f4cfaf50da99ce455fa9034663090a1a8fadf24cfd8",
    "compliance-clear":
        "0be43741963f27f27fc35444c730ef6528335b235f07d7ba6a9d5e67311b0d49",
    "compliance-match":
        "63a6c1fb01fdf3c215baa86db848b5b2cf91501376124b246efa5bfa6ccae3a6",
    "compliance-possible_match":
        "acf50b08aa435226915d158dffbef13c89fc5b53d4c5f567f1dd16cdce5c1bd3",
    "compliance-unavailable":
        "a49a4ddf0a14d7ae0721433eb4e6efd51fb6af78b4b96c34f0c95c75f4509e79",
    "operational":
        "524c9259fcfc8bfdbb3830e20674c4f692e1ba707eec04acbc4e129af539ff54",
    "reputation":
        "3b936bb2efd274d5a424604292100ab3744818d9d098353d9c683c0f93dc775c",
    "strategic":
        "b765563476b56605a92f54cb0ed76c450be21ca6c6a9cc3e8a4fcd459e052501",
}


def _request_sha256(calls) -> str:
    sent = [[type(m).__name__, m.content] for messages in calls for m in messages]
    return hashlib.sha256(json.dumps(sent, ensure_ascii=False).encode()).hexdigest()


@pytest.mark.parametrize("key", sorted(REQUEST_SHA256))
def test_each_agent_sends_exactly_the_recorded_request(fake_llm, key):
    name, _, ofac = key.partition("-")
    state = make_state()
    if ofac:
        state["compliance_data"]["ofac_status"] = ofac
    # pipeline._state adds the news last, where the reputation agent used to
    # while running: the same request, so the same hash
    state["reputation_data"]["recent_news"] = state["compliance_data"]["recent_news"]
    run_agent = {c[0]: c[1] for c in AGENT_CASES}[name]
    asyncio.run(run_agent(state))
    assert _request_sha256(fake_llm.calls) == REQUEST_SHA256[key]


# ── The strategic agent sees the sanctions screen ─────────

def _pipeline_state(ofac_status):
    from app.orchestrator import pipeline

    collected = pipeline.Collected(
        vendor=vendors.OKTA.as_dict(),
        financial_data={"revenue_growth": 5.0, "industry": "Software"},
        industry="Software",
        compliance_data={"ofac_status": ofac_status, "ofac_clear": ofac_status == "clear",
                         "ofac_matches": [], "news_red_flags": [], "recent_news": []},
        certifications={"certifications_found": ["SOC2_Type2"]},
        rag={},
    )
    state, _ = pipeline._state(collected, "Okta", CLIENT_PROFILE, {}, "eval-1")
    return state


@pytest.mark.parametrize("status", ["clear", "match", "possible_match", "unavailable"])
def test_the_strategic_agent_is_given_the_ofac_screen_result(fake_llm, status):
    # "active OFAC sanctions" is a dealbreaker it scores; it must read the
    # screen's result, not guess it
    state = _pipeline_state(status)
    assert state["strategic_data"]["ofac_status"] == status
    asyncio.run(run_strategic_agent(state))
    analysis = fake_llm.calls[0][0].content
    assert f'"ofac_status": "{status}"' in analysis
    assert f"'ofac_status': '{status}'" in fake_llm.scoring_messages[1].content


def test_a_screen_that_never_ran_is_none_not_clear():
    from app.orchestrator import pipeline

    collected = pipeline.Collected(
        vendor=vendors.OKTA.as_dict(), financial_data={}, industry="Software",
        compliance_data={}, certifications={}, rag={},
    )
    state, _ = pipeline._state(collected, "Okta", CLIENT_PROFILE, {}, "eval-1")
    assert state["strategic_data"]["ofac_status"] is None
