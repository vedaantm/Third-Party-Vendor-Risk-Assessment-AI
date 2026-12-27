from app.agents.base_agent import BaseAgent
from app.orchestrator.state import VendorRiskState
from app.prompts import load_prompt


class OperationalAgent(BaseAgent):

    system = load_prompt("operational_system", 1)

    @property
    def domain_data_key(self) -> str:
        return "operational_data"


async def run_operational_agent(state: VendorRiskState) -> dict:
    agent = OperationalAgent()
    return await agent.run(state)