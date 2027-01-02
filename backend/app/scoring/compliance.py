"""
The compliance score, from the evidence tiers (Phase 3, item 5; ADR 0048).

  required certifications   55 × the mean weight of the industry's required
                            certifications (compliance_agent.INDUSTRY_CERT_MAP):
                            each at its evidence tier's weight, 0 when missing.
                            A plain SOC 2 of unknown type counts at 3/4 for a
                            required SOC 2 Type II. An industry with none
                            required gets all 55.
  other certifications      6 × each one's tier weight, at most 25
  OFAC screening            clear 20; possible match or unavailable 5; a
                            match makes the whole score 0
  compliance news           -5 for each news red flag, at most -15

The agent's model still writes the analysis, the explanation and the red
flags, and keeps its confidence; the number is this one.
"""

from __future__ import annotations

TIER_WEIGHT = {
    "VERIFIED_REGISTRY": 1.0,
    "CORROBORATED": 0.85,
    "SELF_REPORTED_UNVERIFIABLE": 0.4,
    "CONTRADICTED": 0.0,
    # An uploaded report's tiers (app/services/documents/assessment.py)
    "VERIFIED_DOCUMENT": 1.0,
    "UNVERIFIED_DOCUMENT": 0.4,
    "EXPIRED": 0.0,
}
DEFAULT_WEIGHT = TIER_WEIGHT["CORROBORATED"]  # a certification with no tier recorded
REQUIRED_POINTS = 55.0
OTHER_POINTS_EACH, OTHER_POINTS_MAX = 6.0, 25.0
OFAC_POINTS = {"clear": 20.0, "possible_match": 5.0, "unavailable": 5.0, "match": 0.0}
MATCH_CAP = 0.0  # a sanctions match scores 0, as the prompt's automatic override did
NEWS_FLAG_PENALTY, NEWS_PENALTY_MAX = 5.0, 15.0
PLAIN_SOC2_SHARE = 0.75
REGULATIONS = {"GDPR", "CCPA", "SOX", "FCPA", "HIPAA", "PCI"}


def _weight(cert: str, tiers: dict) -> float:
    return TIER_WEIGHT.get(tiers.get(cert, ""), DEFAULT_WEIGHT)


def score(compliance_data: dict, required: list[str]) -> dict:
    found = [
        c
        for c in compliance_data.get("certifications_found") or []
        if c not in REGULATIONS
    ]
    tiers = compliance_data.get("certification_evidence_tiers") or {}
    held = set(found)

    weights = {}
    for cert in required:
        if cert in held:
            weights[cert] = _weight(cert, tiers)
        elif cert == "SOC2_Type2" and "SOC2" in held:
            weights[cert] = _weight("SOC2", tiers) * PLAIN_SOC2_SHARE
        else:
            weights[cert] = 0.0
    required_points = (
        REQUIRED_POINTS * sum(weights.values()) / len(weights)
        if weights
        else REQUIRED_POINTS
    )
    counted = set(required) | ({"SOC2"} if "SOC2_Type2" in required else set())
    others = sorted(c for c in held if c not in counted)
    other_points = min(
        OTHER_POINTS_MAX, OTHER_POINTS_EACH * sum(_weight(c, tiers) for c in others)
    )
    ofac = compliance_data.get("ofac_status") or "unavailable"
    ofac_points = OFAC_POINTS.get(ofac, OFAC_POINTS["unavailable"])
    news = compliance_data.get("news_red_flags") or []
    news_penalty = min(NEWS_PENALTY_MAX, NEWS_FLAG_PENALTY * len(news))

    total = required_points + other_points + ofac_points - news_penalty
    if ofac == "match":
        total = min(total, MATCH_CAP)
    total = max(0.0, min(100.0, total))
    return {
        "score": round(total, 2),
        "required": {c: round(w, 3) for c, w in weights.items()},
        "required_points": round(required_points, 2),
        "other_certifications": others,
        "other_points": round(other_points, 2),
        "ofac_status": ofac,
        "ofac_points": ofac_points,
        "news_penalty": news_penalty,
    }
