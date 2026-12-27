from app.agents.base_agent import BaseAgent
from app.orchestrator.state import VendorRiskState
from app.prompts import load_prompt


class StrategicAgent(BaseAgent):

    system = load_prompt("strategic_system", 1)
    scoring = load_prompt("strategic_scoring", 1)

    @property
    def domain_data_key(self) -> str:
        return "strategic_data"

    def _build_user_prompt(
        self,
        vendor_name: str,
        domain_data: dict,
        reasoning: str
    ) -> str:
        client = domain_data.get("client_profile", {})
        priorities  = client.get("priorities", [])
        dealbreakers = client.get("dealbreakers", [])
        nice_to_have = client.get("nice_to_have", [])

        return self.scoring.render(
            vendor_name=vendor_name,
            industry=str(domain_data.get('industry', 'Unknown')),
            years_in_operation=str(domain_data.get('years_in_operation', 'Unknown')),
            certifications=str(domain_data.get('certifications', [])),
            client_name=str(client.get('company_name', 'Unknown')),
            client_industry=str(client.get('industry', 'Unknown')),
            contract_value=f"{client.get('contract_value', 0):,}",
            contract_years=str(client.get('contract_years', 1)),
            risk_appetite=str(client.get('risk_appetite', 'medium')),
            priorities='\n'.join(f'- {p}' for p in priorities),
            dealbreakers='\n'.join(f'- {d}' for d in dealbreakers),
            nice_to_have='\n'.join(f'- {n}' for n in nice_to_have),
            reasoning=reasoning,
            vendor_data=str(domain_data),
        )


async def run_strategic_agent(state: VendorRiskState) -> dict:
    agent = StrategicAgent()
    return await agent.run(state)