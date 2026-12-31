import json
from app.agents import vendor_content
from app.agents.base_agent import BaseAgent
from app.prompts import load_prompt
from app.orchestrator.state import VendorRiskState


class ReputationAgent(BaseAgent):

    system = load_prompt("reputation_system", 1)
    scoring = load_prompt("reputation_scoring", 2)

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

        # Fenced, as in the analysis (ADR 0045)
        news_text = "\n".join(
            vendor_content.news_block(a) for a in news if isinstance(a, dict)
        ) if news else "No news articles found."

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
    # The vendor's news is in reputation_data already: the pipeline puts it
    # there with the rest of the agent's input (pipeline._state)
    agent = ReputationAgent()
    return await agent.run(state)
