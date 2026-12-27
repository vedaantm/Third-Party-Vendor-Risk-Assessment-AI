import json
from app.agents.base_agent import BaseAgent
from app.prompts import load_prompt
from app.orchestrator.state import VendorRiskState


class ReputationAgent(BaseAgent):

    system = load_prompt("reputation_system", 1)
    scoring = load_prompt("reputation_scoring", 1)

    @property
    def domain_data_key(self) -> str:
        return "reputation_data"

    def _build_user_prompt(
        self,
        vendor_name: str,
        domain_data: dict,
        reasoning: str
    ) -> str:
        news    = domain_data.get("recent_news", [])
        flags   = domain_data.get("news_red_flags", [])
        certs   = domain_data.get("certifications", [])

        news_text = "\n".join([
            f"- [{a.get('source', '')}] {a.get('title', '')} | "
            f"{a.get('snippet', '')}"
            for a in news
        ]) if news else "No news articles found."

        return self.scoring.render(
            vendor_name=vendor_name,
            industry=str(domain_data.get('industry', 'Unknown')),
            years_in_operation=str(domain_data.get('years_in_operation', 'Unknown')),
            certifications=str(certs),
            red_flags=str(flags),
            news=news_text,
            reasoning=reasoning,
        )


async def run_reputation_agent(state: VendorRiskState) -> dict:
    # Pass news into reputation_data from compliance_data
    compliance = state.get("compliance_output") or {}
    rep_data   = state.get("reputation_data", {})
    rep_data["recent_news"] = state.get(
        "compliance_data", {}
    ).get("recent_news", [])
    state["reputation_data"] = rep_data

    agent = ReputationAgent()
    return await agent.run(state)