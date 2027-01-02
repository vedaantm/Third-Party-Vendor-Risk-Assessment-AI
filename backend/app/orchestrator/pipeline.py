# backend/app/orchestrator/pipeline.py

"""
One evaluation, from vendor name to recommendation (ADR 0022).

Two halves, so an eval runs exactly the code production runs:

  collect()  everything read from the outside world, through a
             DataSource: live in production, a snapshot in evals.
  assess()   the agents and the meta-agent over what was collected.

Each half is made of steps (read_financials, read_compliance,
read_certifications, prepare; build_state, run_agent, decide). collect()
and assess() compose them in-process, side by side where they don't
depend on each other; the evaluation workflow (app/workflows, ADR 0049)
runs the same steps as durable activities, in the same order. The eval
harness (tests/eval/harness.py) replays a snapshot through collect() and
assess().
"""

import asyncio
import copy
import uuid
from dataclasses import dataclass
from typing import Any

from app.agents.base_agent import BaseAgent
from app.agents.compliance_agent import ComplianceAgent, run_compliance_agent
from app.agents.financial_agent import FinancialAgent, run_financial_agent
from app.agents.meta_agent import run_meta_agent
from app.agents.operational_agent import OperationalAgent, run_operational_agent
from app.agents.reputation_agent import ReputationAgent, run_reputation_agent
from app.agents.retry import run_agent_with_retry
from app.agents.strategic_agent import StrategicAgent, run_strategic_agent
from app.guardrails import prompt_guard
from app.guardrails.clean import clean_collected
from app.llm.errors import describe_failure
from app.log import get_logger
from app.orchestrator.sources import DataSource, Step, no_step
from app.prompts import hash_prompts
from app.services.companies.identity import VendorIdentity

log = get_logger(__name__)

# The specialist agents, in the order they run
AGENTS = ("financial", "compliance", "operational", "reputation", "strategic")
AGENT_PROGRESS = {
    "financial": 40,
    "compliance": 54,
    "operational": 66,
    "reputation": 78,
    "strategic": 88,
}
AGENT_CLASSES: dict[str, type[BaseAgent]] = {
    "financial": FinancialAgent,
    "compliance": ComplianceAgent,
    "operational": OperationalAgent,
    "reputation": ReputationAgent,
    "strategic": StrategicAgent,
}
# Every prompt version the agents are built from, as one sha256 (ADR 0029).
# Stored with each evaluation: two evaluations with the same hash asked the
# model with the same wording.
PROMPT_HASH = hash_prompts(p for cls in AGENT_CLASSES.values() for p in cls.prompts())


def models_used(agent_results: dict[str, Any]) -> str | None:
    """The models the agents ran on, sorted and comma-separated; None when no agent ran."""
    models = {r["model"] for r in agent_results.values() if r and r.get("model")}
    return ",".join(sorted(models)) or None


# No fixed pauses between model calls: the rate limiter makes each request
# wait for its provider's and its org's tokens (app/llm/ratelimit.py, ADR 0049)


def _runners() -> dict[str, Any]:
    # Looked up at call time, so tests can replace one agent
    return {
        "financial": run_financial_agent,
        "compliance": run_compliance_agent,
        "operational": run_operational_agent,
        "reputation": run_reputation_agent,
        "strategic": run_strategic_agent,
    }


@dataclass
class Collected:
    """Everything an evaluation read from the outside world."""

    vendor: dict  # VendorIdentity.as_dict(): the company it was read for
    financial_data: dict
    industry: str | None
    compliance_data: dict  # sanctions and news, before certifications are merged in
    certifications: dict  # discover_certifications' result
    rag: dict[str, str]  # RAG context per agent ("" for none)
    # The injection check (ADR 0046): {"status", "findings"}; None in run
    # records from before it
    injection: dict | None = None


@dataclass
class Outcome:
    collected: Collected
    agent_results: dict[str, Any]  # an output dict, or None if the agent failed
    agent_errors: dict[str, str]
    meta: dict
    response: dict  # what the job's result and the API return


async def collect(
    source: DataSource,
    vendor: VendorIdentity,
    client_profile: dict,
    org_id: str,
    step: Step = no_step,
) -> Collected:
    """
    vendor is the company the user chose (ADR 0024). Market data and
    certifications are read for its identifiers; sanctions, news and the
    RAG context are searched by its name.

    Financials then sanctions (which need the industry the financials
    give) run alongside certification discovery (ADR 0049).
    """
    await step("Collecting financial data, sanctions and certifications", 5)

    async def financials_then_sanctions() -> tuple[dict, dict]:
        financial_data = await read_financials(source, vendor)
        compliance_data = await read_compliance(
            source, vendor.name, industry_of(financial_data, client_profile)
        )
        return financial_data, compliance_data

    (financial_data, compliance_data), certifications = await together(
        financials_then_sanctions(), read_certifications(source, vendor, step)
    )
    await step("Screening outside text and retrieving context", 24)
    return await prepare(
        source,
        vendor,
        client_profile,
        org_id,
        financial_data,
        compliance_data,
        certifications,
    )


async def together(*steps: Any) -> list[Any]:
    """
    The steps' results, run side by side. The first failure is raised as
    itself (not an ExceptionGroup, so the job's message names it) and the
    other steps are cancelled.
    """
    tasks = [asyncio.ensure_future(s) for s in steps]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


def industry_of(financial_data: dict, client_profile: dict) -> str | None:
    return financial_data.get("industry", client_profile["industry"])


async def read_financials(source: DataSource, vendor: VendorIdentity) -> dict:
    """Market data for the vendor's identifiers, cleaned as soon as it is read (ADR 0044)."""
    return _untrusted("financials", vendor.name, await source.financials(vendor))


async def read_compliance(
    source: DataSource, vendor_name: str, industry: str | None
) -> dict:
    """Sanctions and news, cleaned as soon as they are read."""
    return _untrusted(
        "compliance", vendor_name, await source.compliance(vendor_name, industry)
    )


async def read_certifications(
    source: DataSource, vendor: VendorIdentity, step: Step = no_step
) -> dict:
    """Certification discovery's result, cleaned as soon as it is read."""
    return _untrusted(
        "certifications", vendor.name, await source.certifications(vendor, step)
    )


async def prepare(
    source: DataSource,
    vendor: VendorIdentity,
    client_profile: dict,
    org_id: str,
    financial_data: dict,
    compliance_data: dict,
    certifications: dict,
) -> Collected:
    """
    News and certification quotes are screened for prompt injection
    (ADR 0046): a flagged one is dropped, and so is a certification whose
    only evidence it was. The RAG context is the app's own knowledge base
    and is not touched; retrieval reads the shared knowledge base and this
    org's own past evaluations only (ADR 0010).
    """
    industry = industry_of(financial_data, client_profile)
    injection = await screen_outside(compliance_data, certifications)
    rag = {
        name: await source.rag_context(vendor.name, industry, name, org_id)
        for name in AGENTS
    }
    return Collected(
        vendor.as_dict(),
        financial_data,
        industry,
        compliance_data,
        certifications,
        rag,
        injection,
    )


def _news_text(article: dict) -> str:
    """What the fence shows of an article (vendor_content.news_block)."""
    return "\n".join(
        str(article.get(k)) for k in ("title", "snippet") if article.get(k)
    )


async def screen_outside(compliance_data: dict, certifications: dict) -> dict:
    """
    Screens the news and the certification evidence in place, and returns
    the check's outcome with the judge's own (its passages were screened
    before it read them).
    """
    news = [a for a in compliance_data.get("recent_news") or [] if isinstance(a, dict)]
    news_check = await prompt_guard.ascreen(
        [_news_text(a) for a in news],
        "news",
        [str(a.get("source") or a.get("url") or "") for a in news],
    )
    if "recent_news" in compliance_data:
        compliance_data["recent_news"] = [news[i] for i in news_check.kept]

    evidence = [str(e) for e in certifications.get("evidence") or []]
    evidence_check = await prompt_guard.ascreen(
        evidence,
        "certification evidence",
        [e.split(" — ", 1)[0] for e in evidence],
    )
    if evidence_check.findings:
        kept = [evidence[i] for i in evidence_check.kept]
        backed = {e.split(" — ", 1)[0] for e in kept}
        dropped = {f.where for f in evidence_check.findings} - backed
        certifications["evidence"] = kept
        certifications["certifications_found"] = [
            c
            for c in certifications.get("certifications_found") or []
            if c not in dropped
        ]
        tiers = certifications.get("certification_evidence_tiers") or {}
        certifications["certification_evidence_tiers"] = {
            c: t for c, t in tiers.items() if c not in dropped
        }

    judge = certifications.get("injection") or {}
    statuses = [news_check.status, evidence_check.status]
    if judge.get("status"):
        statuses.append(judge["status"])
    findings = [f.as_dict() for f in news_check.findings + evidence_check.findings]
    findings = list(judge.get("findings") or []) + findings
    return {"status": prompt_guard.combine(*statuses), "findings": findings}


def _untrusted(source: str, vendor_name: str, data: dict) -> dict:
    """data with invisible characters removed and every string and list capped."""
    cleaned, counts = clean_collected(data)
    if any(counts.values()):
        log.info("guardrail.cleaned", vendor=vendor_name, source=source, **counts)
    return cleaned


def _state(
    collected: Collected,
    vendor_name: str,
    client_profile: dict,
    weights: dict,
    evaluation_id: str,
) -> tuple[dict, dict]:
    financial_data = collected.financial_data
    industry = collected.industry
    cert_discovery = collected.certifications
    compliance_data = collected.compliance_data
    compliance_data["certifications_found"] = cert_discovery.get(
        "certifications_found", []
    )
    compliance_data["certification_evidence_tiers"] = cert_discovery.get(
        "certification_evidence_tiers", {}
    )
    compliance_data["regulatory_frameworks_disclosed"] = cert_discovery.get(
        "regulatory_frameworks_disclosed", []
    )
    compliance_data["cert_evidence"] = cert_discovery.get("evidence", [])
    compliance_data["cert_sources_checked"] = cert_discovery.get("sources_checked", [])
    compliance_data["edgar_cik"] = cert_discovery.get("edgar_cik")

    state = {
        "vendor_id": f"v-{uuid.uuid4().hex[:6]}",
        "vendor_name": vendor_name,
        "company_id": client_profile["company_name"].lower().replace(" ", "-"),
        "evaluation_id": evaluation_id,
        "weight_financial": weights.get("financial", 0.30),
        "weight_compliance": weights.get("compliance", 0.25),
        "weight_operational": weights.get("operational", 0.20),
        "weight_reputation": weights.get("reputation", 0.10),
        "weight_strategic": weights.get("strategic", 0.15),
        "financial_data": financial_data,
        "compliance_data": compliance_data,
        "operational_data": {
            "vendor_name": vendor_name,
            "industry": industry,
            "years_in_operation": financial_data.get("years_in_operation"),
            "company_size": (
                "large"
                if (financial_data.get("ebitda") or 0) > 1_000_000_000
                else "mid"
                if (financial_data.get("ebitda") or 0) > 100_000_000
                else "small"
            ),
            "ebitda": financial_data.get("ebitda"),
            "revenue_growth": financial_data.get("revenue_growth"),
        },
        "reputation_data": {
            "vendor_name": vendor_name,
            "industry": industry,
            "years_in_operation": financial_data.get("years_in_operation"),
            "certifications": compliance_data.get("certifications_found", []),
            "news_red_flags": compliance_data.get("news_red_flags", []),
            "ofac_status": compliance_data.get("ofac_status"),
            "ofac_clear": compliance_data.get("ofac_clear"),
            "revenue_growth": financial_data.get("revenue_growth"),
        },
        "strategic_data": {
            "vendor_name": vendor_name,
            "industry": industry,
            "years_in_operation": financial_data.get("years_in_operation"),
            "revenue_growth": financial_data.get("revenue_growth"),
            "gross_margin": financial_data.get("gross_margin"),
            "ebitda": financial_data.get("ebitda"),
            "certifications": compliance_data.get("certifications_found", []),
            # Every client profile lists "active OFAC sanctions" as a
            # dealbreaker: without the screen's result the agent could only
            # guess it, or recall it from training
            "ofac_status": compliance_data.get("ofac_status"),
            "client_profile": client_profile,
        },
        "injection": collected.injection or {"status": "off", "findings": []},
        "pipeline_status": "running",
        "conflict_detected": False,
        "data_complete": True,
        "missing_fields": [],
    }
    for name in AGENTS:
        rag_context = collected.rag.get(name, "")
        if rag_context:
            state[f"{name}_data"]["rag_context"] = rag_context
            log.info("rag.context_injected", agent=name)
    # After the RAG context, where the reputation agent used to add it while
    # running: the key order is part of the agent's prompt text
    state["reputation_data"]["recent_news"] = compliance_data.get("recent_news", [])
    return state, compliance_data


def agent_inputs(
    collected: Collected, vendor_name: str, client_profile: dict
) -> dict[str, dict]:
    """
    Each agent's domain data, exactly as assess() gives it to the agent
    (the faithfulness judge reads it, ADR 0033). collected is not changed.
    """
    state, _ = _state(
        copy.deepcopy(collected), vendor_name, client_profile, {}, "inputs"
    )
    return {name: state[f"{name}_data"] for name in AGENTS}


def build_state(
    collected: Collected,
    vendor_name: str,
    client_profile: dict,
    weights: dict,
    evaluation_id: str,
) -> dict:
    """The agents' shared input. collected is not changed."""
    state, _ = _state(
        copy.deepcopy(collected), vendor_name, client_profile, weights, evaluation_id
    )
    return state


async def run_agent(name: str, state: dict) -> tuple[dict | None, str | None]:
    """
    One specialist agent over its own copy of state: (its output, None),
    or (None, why it has no score, in words a user can act on). No agent
    reads another's output, so the five run side by side.
    """
    try:
        result = await run_agent_with_retry(
            _runners()[name], copy.deepcopy(state), name
        )
        return result, None
    except Exception as e:
        log.warning("agent.failed", agent=name, error=str(e), exc_info=True)
        return None, describe_failure(e)


async def assess(
    collected: Collected,
    vendor_name: str,
    client_profile: dict,
    weights: dict,
    evaluation_id: str,
    step: Step = no_step,
) -> Outcome:
    """The agents, side by side, and the meta-agent. collected is not changed."""
    await step("Preparing agent context", 28)
    state = build_state(collected, vendor_name, client_profile, weights, evaluation_id)

    await step("Running the five analysis agents", 40)
    outputs = await asyncio.gather(*(run_agent(name, state) for name in AGENTS))
    agent_results = {name: out[0] for name, out in zip(AGENTS, outputs, strict=True)}
    agent_errors = {
        name: out[1] for name, out in zip(AGENTS, outputs, strict=True) if out[1]
    }

    await step("Synthesising recommendation (meta-agent)", 92)
    meta, response = await decide(
        state, collected.vendor, agent_results, agent_errors, vendor_name, evaluation_id
    )
    return Outcome(collected, agent_results, agent_errors, meta, response)


async def decide(
    state: dict,
    vendor: dict,
    agent_results: dict[str, Any],
    agent_errors: dict[str, str],
    vendor_name: str,
    evaluation_id: str,
) -> tuple[dict, dict]:
    """
    The meta-agent over the agents' outputs: (its result, the response the
    job and the API return). state is build_state()'s; vendor is
    Collected.vendor.
    """
    state = copy.deepcopy(state)
    compliance_data = state["compliance_data"]
    industry = state["operational_data"]["industry"]
    for name in AGENTS:
        state[f"{name}_output"] = agent_results.get(name)

    # Ensure compliance output has cert tiers for meta-agent.
    # Sanctions status is NOT taken from here by the meta-agent — it
    # reads compliance_data directly, so it survives a failed
    # compliance agent. This overwrite just keeps the stored agent
    # output consistent with the deterministic screen.
    if state.get("compliance_output"):
        state["compliance_output"]["certification_evidence_tiers"] = (
            compliance_data.get("certification_evidence_tiers", {})
        )
        state["compliance_output"]["sanctions_clear"] = compliance_data.get(
            "ofac_clear"
        )
        if agent_results.get("compliance"):
            agent_results["compliance"]["certification_evidence_tiers"] = (
                compliance_data.get("certification_evidence_tiers", {})
            )

    meta = await run_meta_agent(state)  # type: ignore[arg-type]

    response = {
        "evaluation_id": evaluation_id,
        "vendor_name": vendor_name,
        # Which company this is, as the user chose it: "Evaluated as …"
        "vendor_identity": vendor,
        "recommendation": meta.get("final_recommendation"),
        "composite_score": meta.get("composite_score"),
        "risk_score": meta.get("risk_score"),
        "fit_score": meta.get("fit_score"),
        "confidence": meta.get("aggregate_confidence"),
        "dealbreaker_status": meta.get("dealbreaker_status"),
        "ofac_status": meta.get("ofac_status"),
        "ofac_matches": compliance_data.get("ofac_matches", []),
        "unavailable_agents": meta.get("unavailable_agents", []),
        "truncated_agents": meta.get("truncated_agents", []),
        "fallback_agents": meta.get("fallback_agents", []),
        # Analyses citing figures or sources their input lacks (ADR 0048)
        "ungrounded_agents": meta.get("ungrounded_agents", []),
        # What the prompt-injection check dropped, or why it didn't run (ADR 0046)
        "injection_check": meta.get(
            "injection_check", {"status": "off", "findings": []}
        ),
        "agent_errors": agent_errors,
        "prompt_hash": PROMPT_HASH,
        "model_id": models_used(agent_results),
        "agent_models": {
            name: agent_results[name].get("model")
            for name in AGENTS
            if agent_results.get(name)
        },
        "agent_scores": {
            name: (
                agent_results[name].get("score") if agent_results.get(name) else None
            )
            for name in AGENTS
        },
        "red_flags": meta.get("all_red_flags", []),
        "final_explanation": meta.get("final_explanation"),
        "certifications_found": compliance_data.get("certifications_found", []),
        "certification_evidence_tiers": compliance_data.get(
            "certification_evidence_tiers", {}
        ),
        "regulatory_frameworks_disclosed": compliance_data.get(
            "regulatory_frameworks_disclosed", []
        ),
        "cert_evidence": compliance_data.get("cert_evidence", []),
        "edgar_cik": compliance_data.get("edgar_cik"),
        "industry": industry,
    }
    return meta, response
