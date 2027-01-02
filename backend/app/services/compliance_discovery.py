# backend/app/services/compliance_discovery.py

"""
Single entry point for certification discovery.

Fix 2: Regulations never enter certification_evidence_tiers.
Fix 3: Web fallback skipped when 2+ VERIFIED_REGISTRY certs already found.
"""

from app.guardrails import prompt_guard
from app.log import get_logger
from app.services.certs.web import discover_via_web
from app.services.companies.identity import VendorIdentity
from app.services.csa_star_connector import check_csa_star
from app.services.edgar_pipeline import discover_certifications_from_edgar
from app.services.fedramp_connector import check_fedramp

log = get_logger(__name__)

# Regulations and compliance frameworks that companies are subject to
# or help clients comply with — not certifications they hold themselves.
REGULATORY_ONLY = {
    "GDPR", "CCPA", "SOX", "FCPA",    # data/financial regulations
    "HIPAA",                            # US health data regulation
    "EMA", "FDA", "GxP", "GMP",        # pharma/life sciences regulations
    "FISMA", "FERC", "NERC",           # US government/energy regulations
    "PCI",                              # keep PCI_DSS cert but filter raw "PCI" mentions
}

_TIER_RANK = {"VERIFIED_REGISTRY": 3, "CORROBORATED": 2, "SELF_REPORTED_UNVERIFIABLE": 1}


def _drop_plain_soc2(tiers: dict, evidence: list) -> None:
    """
    A SOC 2 Type 1 or Type 2 report already says SOC 2, as judge_pages
    decides within one call; this decides across sources (a filing and the
    web, or two judge calls). Plain SOC2 stays when it is better evidenced:
    a 10-K's "SOC 2" is VERIFIED_REGISTRY, a trust page's "Type II" is not.
    """
    if "SOC2" not in tiers:
        return
    typed = [tiers[t] for t in ("SOC2_Type1", "SOC2_Type2") if t in tiers]
    plain = _TIER_RANK.get(tiers["SOC2"], 0)
    if any(_TIER_RANK.get(t, 0) >= plain for t in typed):
        del tiers["SOC2"]
        evidence[:] = [e for e in evidence if not e.startswith("SOC2 — ")]


def _add_web(tiers: dict, evidence_list: list, sources_used: list,
             regulatory_disclosures: set, unavailable: list, web_result: dict) -> None:
    """
    What a web judgement adds to the registries' and the filing's findings:
    each certification they lack, as CORROBORATED, and all its evidence.
    """
    if web_result.get("certifications_found"):
        for cert in web_result["certifications_found"]:
            if cert not in REGULATORY_ONLY and cert not in tiers:
                tiers[cert] = "CORROBORATED"
        evidence_list.extend(web_result.get("evidence", []))
        sources_used.extend(web_result.get("sources_checked", []))

    regulatory_disclosures.update(
        web_result.get("regulatory_frameworks_disclosed", [])
    )
    if web_result.get("search_unavailable"):
        # Not "nothing found": the search never answered (ADR 0030)
        unavailable.append("Web search")


def with_web_result(found: dict, web_result: dict) -> dict:
    """
    found, a discover_certifications result, as if web_result had been part
    of its web step: the same merge. The red-team replays add a poisoned
    page's judgement to a recorded result with it (ADR 0047).
    """
    tiers = dict(found.get("certification_evidence_tiers") or {})
    evidence_list = list(found.get("evidence") or [])
    sources_used = list(found.get("sources_checked") or [])
    regulatory_disclosures = set(found.get("regulatory_frameworks_disclosed") or [])
    unavailable = list(found.get("sources_unavailable") or [])
    _add_web(tiers, evidence_list, sources_used, regulatory_disclosures,
             unavailable, web_result)
    _drop_plain_soc2(tiers, evidence_list)
    injection = prompt_guard.merge(found.get("injection"), web_result.get("injection"))
    # found's own order first: a recorded result may keep its tiers sorted,
    # and the list's order is part of the agents' prompts
    kept = [c for c in found.get("certifications_found") or [] if c in tiers]
    return {
        **found,
        **({"injection": injection} if injection else {}),
        "certifications_found": kept + [c for c in tiers if c not in kept],
        "certification_evidence_tiers": tiers,
        "evidence": evidence_list,
        "regulatory_frameworks_disclosed": sorted(regulatory_disclosures),
        "sources_checked": sources_used,
        "sources_unavailable": unavailable,
    }


async def discover_certifications(vendor: VendorIdentity) -> dict:
    """
    EDGAR reads the vendor's own CIK and the web its own domain (ADR 0024);
    the CSA STAR registry is matched on its names (ADR 0028) and FedRAMP's
    on its name.
    """
    company_name = vendor.name
    tiers: dict = {}
    evidence_list: list = []
    regulatory_disclosures: set = set()
    sources_used: list = []
    # Registries that could not be read: their absence from the result is
    # not evidence, and a result missing them is not worth caching
    unavailable: list = []

    # ── 1. SEC EDGAR ──────────────────────────────────────────────────────
    log.info("cert_discovery.source_started", vendor=company_name, source="edgar")
    edgar_result = await discover_certifications_from_edgar(vendor)
    edgar_cik = edgar_result.get("edgar_cik")
    edgar_url = edgar_result.get("edgar_filing_url")

    if edgar_result.get("certifications_found"):
        for cert in edgar_result["certifications_found"]:
            if cert not in REGULATORY_ONLY:
                tiers[cert] = "VERIFIED_REGISTRY"
        evidence_list.extend(edgar_result.get("evidence", []))
        sources_used.append(edgar_url or "EDGAR")

    regulatory_disclosures.update(
        edgar_result.get("regulatory_frameworks_disclosed", [])
    )

    # ── 2. CSA STAR ───────────────────────────────────────────────────────
    # The registry's level decides CSA STAR's tier, over a filing that only
    # names it: "CSA STAR" in a 10-K does not say Level 1 or Level 2, and
    # VERIFIED_REGISTRY is what lets the compliance agent count Level 2's
    # audit against ISO 27001 (ADR 0028).
    log.info("cert_discovery.source_started", vendor=company_name, source="csa_star")
    csa = await check_csa_star(vendor)
    if csa["csa_star_found"]:
        tiers["CSA_STAR"] = csa["csa_star_tier"]
        evidence_list.append(f"CSA_STAR — {csa['csa_star_evidence']}")
        sources_used.append("CSA STAR Registry")
    elif csa["csa_star_status"] == "unavailable":
        unavailable.append("CSA STAR Registry")

    # ── 3. FedRAMP ────────────────────────────────────────────────────────
    log.info("cert_discovery.source_started", vendor=company_name, source="fedramp")
    fedramp = check_fedramp(company_name)
    if fedramp["fedramp_found"]:
        tiers["FedRAMP"] = fedramp["fedramp_tier"]
        evidence_list.append(f"FedRAMP — {fedramp['fedramp_evidence']}")
        sources_used.append("FedRAMP Marketplace")

    # ── 4. Web fallback ───────────────────────────────────────────────────
    # Require 3+ certs from EDGAR before skipping web fallback.
    # A single cert found in a risk disclosure (e.g. "risk of losing FedRAMP
    # authorization") isn't sufficient evidence that we've captured the
    # full cert profile. 3+ certs means EDGAR found a substantive compliance
    # section worth trusting, not just a passing mention.
    edgar_found_certs = len(edgar_result.get("certifications_found", [])) >= 3

    if edgar_found_certs:
        log.info("cert_discovery.web_fallback_skipped", vendor=company_name,
                 edgar_certs=len(edgar_result["certifications_found"]))

    should_run_web = not edgar_found_certs
    web_result: dict = {}

    if should_run_web:
        # No cooldown before the web extraction calls: the model rate
        # limiter paces every request (app/llm/ratelimit.py, ADR 0049)
        log.info("cert_discovery.web_fallback_started", vendor=company_name)
        try:
            web_result = await discover_via_web(vendor)
        except Exception as e:  # noqa: BLE001 - registries' results stand without the web
            log.warning("cert_discovery.web_failed", vendor=company_name,
                        error=f"{type(e).__name__}: {e}"[:300])
            web_result = {}
            unavailable.append("Web search")

        _add_web(tiers, evidence_list, sources_used, regulatory_disclosures,
                 unavailable, web_result)

    _drop_plain_soc2(tiers, evidence_list)
    # What the judge dropped from the filing's and the pages' passages: the
    # evaluation's red flag and REVIEW depend on it (ADR 0046)
    injection = prompt_guard.merge(
        edgar_result.get("injection"), web_result.get("injection")
    )
    return {
        **({"injection": injection} if injection else {}),
        "certifications_found": list(tiers.keys()),
        "certification_evidence_tiers": tiers,
        "evidence": evidence_list,
        "regulatory_frameworks_disclosed": sorted(regulatory_disclosures),
        "sources_checked": sources_used,
        "sources_unavailable": unavailable,
        "edgar_cik": edgar_cik,
        "edgar_filing_url": edgar_url,
    }