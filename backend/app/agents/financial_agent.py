import json

from app.agents.base_agent import BaseAgent, verdict_line
from app.agents.structured_output import FinancialOutput
from app.guardrails import grounding
from app.orchestrator.state import VendorRiskState
from app.prompts import load_prompt
from app.scoring import financial


class FinancialAgent(BaseAgent):
    """
    Hybrid scoring (ADR 0048): the four sub-scores are computed from the
    figures; the model explains them and may move each by at most 10 points
    with a written reason. Its own score is kept as llm_score, not used.
    """

    system = load_prompt("financial_system", 2)
    scoring = load_prompt("financial_scoring", 1)
    output_schema = FinancialOutput

    @property
    def domain_data_key(self) -> str:
        return "financial_data"

    async def run(self, state: VendorRiskState) -> dict:
        data = financial.shown(dict(state.get("financial_data") or {}))
        computed = financial.compute(data)
        result = await super().run({**state, "financial_data": data})  # type: ignore[typeddict-item]

        applied = financial.apply_adjustments(computed, result.get("adjustments") or [])
        penalty = grounding.CONFIDENCE_PENALTY if result["grounding"]["failed"] else 0.0
        result["llm_score"] = result["score"]
        result["llm_confidence"] = result["confidence"]
        result["score"] = applied["score"]
        result["score_breakdown"] = applied
        result["confidence"] = round(max(0.0, computed.confidence - penalty), 4)
        flags = financial.red_flags(data)
        result["red_flags"] = flags + [f for f in result["red_flags"] if f not in flags]
        return result

    def _build_user_prompt(self, vendor_name: str, domain_data: dict, reasoning: str) -> str:
        key_data = {k: v for k, v in domain_data.items()
                    if k in financial.PROMPT_FIELDS and v is not None}
        return self.scoring.render(
            vendor_name=vendor_name,
            verdict=verdict_line(reasoning),
            key_data=json.dumps(key_data, indent=2) if key_data else "No structured data available.",
            computed=json.dumps(domain_data.get("computed_sub_scores") or {}, indent=2),
        )


async def run_financial_agent(state: VendorRiskState) -> dict:
    agent = FinancialAgent()
    return await agent.run(state)
