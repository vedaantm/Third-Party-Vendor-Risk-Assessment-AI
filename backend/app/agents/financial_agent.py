from app.agents.base_agent import BaseAgent
from app.orchestrator.state import VendorRiskState
from app.prompts import load_prompt


class FinancialAgent(BaseAgent):

    system = load_prompt("financial_system", 1)

    @property
    def domain_data_key(self) -> str:
        return "financial_data"


async def run_financial_agent(state: VendorRiskState) -> dict:
    agent = FinancialAgent()
    return await agent.run(state)