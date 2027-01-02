# backend/app/agents/compliance_agent.py

from app.agents.base_agent import BaseAgent
from app.orchestrator.state import VendorRiskState
from app.prompts import load_prompt, load_texts
from app.scoring import compliance as compliance_score

# ── Industry → Required certifications mapping ─────────────────────────────
#
# CRITICAL RULES FOR THIS MAP:
#   1. Only list certifications companies can actually HOLD
#   2. GDPR, CCPA, SOX, FCPA are REGULATIONS (laws) — never put them here
#      They belong in regulatory_frameworks_disclosed, not certifications_found
#   3. "Required" means the industry benchmark demands it for enterprise contracts
#   4. "Preferred" certs belong in the scoring rubric, not in this required list
#
INDUSTRY_CERT_MAP = {
    # IT / Software / Cloud
    # SOC2 Type II is the single mandatory cert for enterprise SaaS/IT
    # ISO27001 is strongly preferred but NOT mandatory — do not penalise its absence
    "it services":               ["SOC2_Type2"],
    "information technology":    ["SOC2_Type2"],
    "software":                  ["SOC2_Type2"],
    "technology":                ["SOC2_Type2"],
    "saas":                      ["SOC2_Type2"],
    "internet content":          ["SOC2_Type2"],
    "cloud":                     ["SOC2_Type2", "CSA_STAR"],
    "cybersecurity":             ["SOC2_Type2", "ISO27001"],

    # Semiconductors / Hardware
    "semiconductors":            ["ISO9001"],
    "computer hardware":         ["ISO9001"],

    # Finance / Banking
    # SOX is a regulation (law), not a certification — never list it here
    "financial":                 ["SOC1", "SOC2_Type2"],
    "financial services":        ["SOC1", "SOC2_Type2"],
    "banking":                   ["SOC1", "SOC2_Type2"],
    "insurance":                 ["SOC2_Type2"],
    "asset management":          ["SOC2_Type2"],
    "fintech":                   ["SOC2_Type2", "PCI_DSS"],

    # Healthcare
    # HIPAA is a regulation — listed here only to check vendor awareness
    # The real required artifact is a signed BAA (Business Associate Agreement)
    "healthcare":                ["SOC2_Type2"],
    "biotechnology":             ["ISO13485"],
    "pharmaceuticals":           ["ISO13485"],
    "medical devices":           ["ISO13485"],

    # Manufacturing / Industrial
    "manufacturing":             ["ISO9001", "ISO14001"],
    "aerospace":                 ["ISO9001"],
    "automotive":                ["ISO9001"],
    "chemicals":                 ["ISO14001"],
    "defense":                   ["ISO9001"],

    # Retail / E-commerce
    "retail":                    ["PCI_DSS"],
    "discount stores":           ["PCI_DSS"],
    "e-commerce":                ["PCI_DSS", "SOC2_Type2"],
    "consumer goods":            ["ISO9001"],

    # Logistics / Supply Chain
    "logistics":                 ["ISO9001"],
    "shipping":                  ["ISO9001"],
    "transportation":            ["ISO9001"],

    # Energy / Utilities
    "energy":                    ["ISO14001"],
    "utilities":                 ["ISO14001"],
    "oil & gas":                 ["ISO14001", "ISO45001"],

    # Food & Beverage
    "food":                      ["ISO22000"],
    "beverages":                 ["ISO22000"],

    # Telecom
    "telecommunications":        ["ISO27001", "SOC2_Type2"],

    # Default — only apply when no industry match is found
    # ISO9001 is the universal quality baseline
    "default":                   ["ISO9001"],
}


def get_required_certs(industry: str) -> list:
    """
    Returns required certifications for a given industry.
    Matches on partial string so 'Software - Application' matches 'software'.
    Falls back to default if no match found.
    """
    if not industry:
        return INDUSTRY_CERT_MAP["default"]

    industry_lower = industry.lower()

    for key, certs in INDUSTRY_CERT_MAP.items():
        if key in industry_lower or industry_lower in key:
            return certs

    return INDUSTRY_CERT_MAP["default"]


# How each deterministic OFAC screening status is presented to the model.
# The final sanctions decision is made by the meta-agent from ofac_status,
# not from the model's sanctions_clear field.
OFAC_STATUS_TEXT = load_texts("compliance_ofac_status", 1)


class ComplianceAgent(BaseAgent):

    system = load_prompt("compliance_system", 1)
    scoring = load_prompt("compliance_scoring", 1)
    texts = (OFAC_STATUS_TEXT,)

    @property
    def domain_data_key(self) -> str:
        return "compliance_data"

    def _build_user_prompt(
        self,
        vendor_name: str,
        domain_data: dict,
        reasoning: str
    ) -> str:
        """
        Compliance-specific Step 2 prompt.

        KEY DESIGN DECISION: Pass certifications_found explicitly so the model
        cannot claim they are missing. The old version passed full domain_data
        which was too large and the model ignored the cert evidence entirely.
        """
        industry = domain_data.get("industry", "Unknown")
        required_certs = get_required_certs(industry)

        # Extract cert data explicitly — this is what the model needs most
        certs_found = domain_data.get("certifications_found", [])
        cert_tiers  = domain_data.get("certification_evidence_tiers", {})
        regulatory  = domain_data.get("regulatory_frameworks_disclosed", [])
        ofac_status = domain_data.get("ofac_status", "unavailable")
        ofac_line   = OFAC_STATUS_TEXT.get(ofac_status, OFAC_STATUS_TEXT["unavailable"])
        ofac_json   = {"clear": "true", "match": "false"}.get(ofac_status, "null")
        news_flags  = domain_data.get("news_red_flags", [])

        # Format cert evidence clearly
        cert_lines = []
        for cert in certs_found:
            tier = cert_tiers.get(cert, "CORROBORATED")
            cert_lines.append(f"  - {cert} [{tier}]")
        cert_str = "\n".join(cert_lines) if cert_lines else "  None found"

        # Check which required certs are satisfied
        certs_found_set = set(certs_found)
        satisfied = [c for c in required_certs if c in certs_found_set]
        missing   = [c for c in required_certs if c not in certs_found_set]

        # Extract verdict from reasoning
        lines = reasoning.split("\n")
        verdict = ""
        for line in reversed(lines):
            line = line.strip().replace("**", "")
            if line and ("verdict" in line.lower() or "recommend" in line.lower()):
                verdict = line[:400]
                break
        if not verdict:
            verdict = lines[-1].strip()[:400] if lines else "Analysis complete."

        return self.scoring.render(
            vendor_name=vendor_name,
            industry=str(industry),
            certifications=cert_str,
            required=str(required_certs),
            satisfied=str(satisfied),
            missing=str(missing),
            regulatory=str(regulatory),
            ofac_status=ofac_line,
            news_red_flags=str(news_flags if news_flags else "None"),
            verdict=verdict,
            sanctions_clear=ofac_json,
            certifications_valid=str(list(certs_found)),
        )


    async def run(self, state: VendorRiskState) -> dict:
        """
        The score is computed from the certifications, their evidence tiers,
        the OFAC status and the news (ADR 0048); the model's analysis,
        evidence and red flags are kept, its own score as llm_score.
        """
        result = await super().run(state)
        data = state.get("compliance_data") or {}
        breakdown = compliance_score.score(data, get_required_certs(data.get("industry", "")))
        result["llm_score"] = result["score"]
        result["score"] = breakdown["score"]
        result["score_breakdown"] = breakdown
        return result


async def run_compliance_agent(state: VendorRiskState) -> dict:
    agent = ComplianceAgent()
    return await agent.run(state)