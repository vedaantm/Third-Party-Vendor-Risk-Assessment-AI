"""
Certification discovery: SEC EDGAR, FedRAMP, CSA STAR, the orchestration
in compliance_discovery, and the shared company-name matcher. The web path
and the judge are in test_cert_web.py and test_cert_judge.py.

HTTP and the LLM are faked; live tests hit SEC and the FedRAMP dataset.
"""

import asyncio
import dataclasses
from types import SimpleNamespace

import pytest
import vendors

from app.services import (
    compliance_discovery,
    edgar_pipeline,
    fedramp_connector,
)
from app.services.name_matching import (
    core_tokens,
    names_exact,
    names_match,
    names_overlap,
)


class FakeHTTP:
    """Routes requests.get(url, ...) to canned responses by URL substring."""

    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def get(self, url, *args, **kwargs):
        self.calls.append(url)
        for fragment, response in self.routes.items():
            if fragment in url:
                if isinstance(response, Exception):
                    raise response
                return response
        raise AssertionError(f"unexpected URL in test: {url}")


def response(json_data=None, text="", status=200, headers=None, content=b""):
    return SimpleNamespace(
        json=lambda: json_data,
        text=text,
        status_code=status,
        headers=headers or {},
        content=content or text.encode(),
    )


async def no_sleep(*args, **kwargs):
    return None


# ══════════════════════════════════════════════════════════
# SEC EDGAR
# ══════════════════════════════════════════════════════════


def submissions(name, forms):
    return {
        "name": name,
        "filings": {
            "recent": {
                "form": [f for f, _ in forms],
                "filingDate": ["2026-02-01"] * len(forms),
                "accessionNumber": [acc for _, acc in forms],
                "primaryDocument": [f"doc{i}.htm" for i in range(len(forms))],
            }
        },
    }


def test_resolve_cik_reads_the_vendors_own_cik_and_its_latest_annual_filing(
    monkeypatch,
):
    http = FakeHTTP(
        {
            "CIK0001660134.json": response(
                submissions(
                    "Okta, Inc.",
                    [
                        ("8-K", "0001-26-000001"),
                        ("10-K", "0001660134-26-000010"),
                        ("10-K", "old"),
                    ],
                )
            )
        }
    )
    monkeypatch.setattr(edgar_pipeline.requests, "get", http.get)

    cik, name, filing = edgar_pipeline._resolve_cik(vendors.OKTA)
    assert (cik, name) == ("0001660134", "Okta, Inc.")
    assert filing["form"] == "10-K"
    assert filing["url"] == (
        "https://www.sec.gov/Archives/edgar/data/1660134/000166013426000010/doc1.htm"
    )
    assert len(http.calls) == 1  # the submissions only: no ticker map, no name search


def test_resolve_cik_accepts_20f(monkeypatch):
    infosys = dataclasses.replace(
        vendors.OKTA, name="Infosys", names=("Infosys", "Infosys Ltd"), cik="0001067491"
    )
    http = FakeHTTP(
        {
            "CIK0001067491.json": response(
                submissions("Infosys Ltd", [("20-F", "a-b-c")])
            )
        }
    )
    monkeypatch.setattr(edgar_pipeline.requests, "get", http.get)
    assert edgar_pipeline._resolve_cik(infosys)[2]["form"] == "20-F"


def test_an_acronym_vendor_matches_its_registered_name_through_its_other_names(
    monkeypatch,
):
    # "IBM" shares no word with "INTERNATIONAL BUSINESS MACHINES CORP": the
    # old name check rejected IBM's own filing
    http = FakeHTTP(
        {
            "CIK0000051143.json": response(
                submissions("INTERNATIONAL BUSINESS MACHINES CORP", [("10-K", "x")])
            )
        }
    )
    monkeypatch.setattr(edgar_pipeline.requests, "get", http.get)
    cik, name, _ = edgar_pipeline._resolve_cik(vendors.IBM)
    assert (cik, name) == ("0000051143", "INTERNATIONAL BUSINESS MACHINES CORP")


@pytest.mark.parametrize(
    "vendor",
    [vendors.PRIVATE, vendors.TCS],  # unlisted; listed but not an SEC filer
    ids=["unlisted", "listed-without-cik"],
)
def test_a_vendor_without_a_cik_never_searches_edgar(monkeypatch, vendor):
    http = FakeHTTP({})
    monkeypatch.setattr(edgar_pipeline.requests, "get", http.get)
    assert edgar_pipeline._resolve_cik(vendor) == (None, None, None)
    result = asyncio.run(edgar_pipeline.discover_certifications_from_edgar(vendor))
    assert result["edgar_cik"] is None and result["certifications_found"] == []
    assert http.calls == []


def test_registered_name_mismatch_is_rejected_without_a_fallback(monkeypatch):
    http = FakeHTTP(
        {
            "CIK0001660134.json": response(
                submissions("Octa Holdings Ltd", [("10-K", "x")])
            ),
            "browse-edgar": response(text="<a href='?CIK=0000099999'>"),
        }
    )
    monkeypatch.setattr(edgar_pipeline.requests, "get", http.get)
    assert edgar_pipeline._resolve_cik(vendors.OKTA) == (None, None, None)
    assert not any("browse-edgar" in c for c in http.calls)  # no search by name


def test_no_annual_filing_returns_cik_only(monkeypatch):
    http = FakeHTTP(
        {"CIK0001660134.json": response(submissions("Okta, Inc.", [("8-K", "x")]))}
    )
    monkeypatch.setattr(edgar_pipeline.requests, "get", http.get)
    result = asyncio.run(
        edgar_pipeline.discover_certifications_from_edgar(vendors.OKTA)
    )
    assert result["edgar_cik"] == "0001660134"
    assert result["certifications_found"] == [] and result["edgar_filing_url"] is None


def test_extract_relevant_windows_centres_on_terms_and_merges():
    text = (
        "x" * 3000 + " We maintain ISO 27001 and SOC 2 Type II reports. " + "y" * 3000
    )
    windows = edgar_pipeline._extract_relevant_windows(text)
    assert "ISO 27001" in windows and "SOC 2" in windows
    assert "\n---\n" not in windows  # overlapping windows merged into one
    assert len(windows) <= 2 * edgar_pipeline.WINDOW_RADIUS + 60


def test_extract_relevant_windows_respects_total_cap():
    block = "z" * 2000
    text = block.join(f" FedRAMP{i} " for i in range(30))
    assert (
        len(edgar_pipeline._extract_relevant_windows(text))
        <= edgar_pipeline.MAX_TOTAL_CHARS + 200
    )


def test_extract_relevant_windows_without_terms_is_empty():
    assert edgar_pipeline._extract_relevant_windows("revenue grew strongly") == ""


def test_edgar_filing_goes_to_the_judge(monkeypatch):
    http = FakeHTTP(
        {
            "CIK0001660134.json": response(
                submissions("Okta, Inc.", [("10-K", "0001-26-1")])
            ),
            "Archives/edgar": response(
                text="<html>We hold ISO 27001 and comply with GDPR and SOX.</html>"
            ),
        }
    )
    monkeypatch.setattr(edgar_pipeline.requests, "get", http.get)
    seen = {}

    async def fake_judge(vendor, pages):
        seen["vendor"], seen["pages"] = vendor, pages
        return {
            "certifications_found": ["ISO27001"],
            "evidence": ["ISO27001 — 10-K"],
            "regulatory_frameworks_disclosed": ["GDPR", "SOX"],
            "uncertain": [],
            "explicitly_not_mentioned": [],
            "sources_checked": [],
        }

    monkeypatch.setattr(edgar_pipeline, "judge_pages", fake_judge)
    result = asyncio.run(
        edgar_pipeline.discover_certifications_from_edgar(vendors.OKTA)
    )
    assert result["certifications_found"] == ["ISO27001"]
    assert set(result["regulatory_frameworks_disclosed"]) == {"GDPR", "SOX"}
    assert result["edgar_filing_url"].endswith("/doc0.htm")
    assert result["sources_checked"] == [result["edgar_filing_url"]]
    assert seen["vendor"] == "Okta, Inc."  # the registered name
    assert "ISO 27001" in seen["pages"][0].text


def test_filing_without_compliance_terms_skips_llm(monkeypatch):
    http = FakeHTTP(
        {
            "CIK0001660134.json": response(
                submissions("Okta, Inc.", [("10-K", "0001-26-1")])
            ),
            "Archives/edgar": response(text="<html>Revenue grew.</html>"),
        }
    )
    monkeypatch.setattr(edgar_pipeline.requests, "get", http.get)

    async def must_not_run(vendor, pages):
        raise AssertionError("LLM should not be called")

    monkeypatch.setattr(edgar_pipeline, "judge_pages", must_not_run)
    result = asyncio.run(
        edgar_pipeline.discover_certifications_from_edgar(vendors.OKTA)
    )
    assert result["certifications_found"] == [] and len(result["sources_checked"]) == 1


# ══════════════════════════════════════════════════════════
# FedRAMP
# ══════════════════════════════════════════════════════════

FEDRAMP_DATA = [
    {
        "Cloud_Service_Provider_Name": "Okta",
        "Cloud_Service_Provider_Package": "Okta Identity Cloud",
        "Designation": "Compliant",
        "Impact_Level": "Moderate",
        "Original_Authorization_Date": "2017-01-01",
    },
    {
        "Cloud_Service_Provider_Name": "ReadyCo",
        "Cloud_Service_Provider_Package": "ReadyCo Platform",
        "Designation": "FedRAMP Ready",
    },
    {
        "Cloud_Service_Provider_Name": "PendingCo",
        "Cloud_Service_Provider_Package": "PendingCo Suite",
        "Designation": "In Process",
        "Stage": "In Process",
    },
    {
        "Cloud_Service_Provider_Name": "Data Systems Inc",
        "Cloud_Service_Provider_Package": "DSI Cloud",
        "Designation": "Compliant",
    },
]


@pytest.fixture
def fedramp_data(monkeypatch):
    monkeypatch.setattr(fedramp_connector, "_fedramp_cache", FEDRAMP_DATA)


@pytest.mark.parametrize(
    "vendor, tier",
    [
        ("Okta", "VERIFIED_REGISTRY"),
        ("Okta, Inc.", "VERIFIED_REGISTRY"),
        ("ReadyCo", "CORROBORATED"),
        ("PendingCo", "CORROBORATED"),
    ],
)
def test_fedramp_tiers(fedramp_data, vendor, tier):
    result = fedramp_connector.check_fedramp(vendor)
    assert result["fedramp_found"] is True and result["fedramp_tier"] == tier


def test_fedramp_evidence_names_package_and_impact_level(fedramp_data):
    evidence = fedramp_connector.check_fedramp("Okta")["fedramp_evidence"]
    assert "Okta Identity Cloud" in evidence and "Moderate" in evidence


@pytest.mark.parametrize(
    "vendor", ["Acme Data Systems", "Oktane Labs", "Unknown Vendor"]
)
def test_fedramp_no_match(fedramp_data, vendor):
    assert fedramp_connector.check_fedramp(vendor) == {
        "fedramp_tier": None,
        "fedramp_evidence": None,
        "fedramp_found": False,
    }


def test_fedramp_download_failure_returns_empty(monkeypatch):
    monkeypatch.setattr(fedramp_connector, "_fedramp_cache", None)
    monkeypatch.setattr(
        fedramp_connector.requests,
        "get",
        FakeHTTP({"fedramp-data": ConnectionError("down")}).get,
    )
    assert fedramp_connector.check_fedramp("Okta")["fedramp_found"] is False


def test_fedramp_data_loaded_once(monkeypatch):
    monkeypatch.setattr(fedramp_connector, "_fedramp_cache", None)
    http = FakeHTTP({"fedramp-data": response({"data": {"Providers": FEDRAMP_DATA}})})
    monkeypatch.setattr(fedramp_connector.requests, "get", http.get)
    fedramp_connector.check_fedramp("Okta")
    fedramp_connector.check_fedramp("ReadyCo")
    assert len(http.calls) == 1


# ══════════════════════════════════════════════════════════
# Discovery orchestration (compliance_discovery)
# ══════════════════════════════════════════════════════════

EMPTY_EDGAR = {
    "certifications_found": [],
    "evidence": [],
    "regulatory_frameworks_disclosed": [],
    "edgar_cik": None,
    "edgar_filing_url": None,
}
NO_CSA = {
    "csa_star_found": False,
    "csa_star_tier": None,
    "csa_star_evidence": None,
    "csa_star_status": "not_listed",
}
NO_FEDRAMP = {"fedramp_found": False, "fedramp_tier": None, "fedramp_evidence": None}


@pytest.fixture
def discovery(monkeypatch):
    """Configurable fakes for every source; records whether web ran."""
    state = SimpleNamespace(
        edgar=dict(EMPTY_EDGAR),
        csa=dict(NO_CSA),
        fedramp=dict(NO_FEDRAMP),
        web={
            "certifications_found": [],
            "evidence": [],
            "regulatory_frameworks_disclosed": [],
            "sources_checked": [],
        },
        web_called=False,
    )

    async def edgar(vendor):
        state.edgar_for = vendor
        return state.edgar

    async def web(vendor):
        state.web_called = True
        state.web_for = vendor
        return state.web

    async def csa(vendor):
        state.csa_for = vendor
        return state.csa

    monkeypatch.setattr(
        compliance_discovery, "discover_certifications_from_edgar", edgar
    )
    monkeypatch.setattr(compliance_discovery, "discover_via_web", web)
    monkeypatch.setattr(compliance_discovery, "check_csa_star", csa)
    monkeypatch.setattr(compliance_discovery, "check_fedramp", lambda n: state.fedramp)
    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    return state


def discover(vendor=vendors.OKTA):
    return asyncio.run(compliance_discovery.discover_certifications(vendor))


def test_registry_tiers_win_over_web(discovery):
    discovery.edgar = {
        **EMPTY_EDGAR,
        "certifications_found": ["SOC2_Type2"],
        "edgar_cik": "0001660134",
        "edgar_filing_url": "https://sec/10k",
    }
    discovery.fedramp = {
        "fedramp_found": True,
        "fedramp_tier": "VERIFIED_REGISTRY",
        "fedramp_evidence": "authorized",
    }
    discovery.web = {
        "certifications_found": ["SOC2_Type2", "FedRAMP", "ISO27001"],
        "evidence": [],
        "regulatory_frameworks_disclosed": [],
        "sources_checked": ["https://okta.com/trust"],
    }
    result = discover()
    assert result["certification_evidence_tiers"] == {
        "SOC2_Type2": "VERIFIED_REGISTRY",
        "FedRAMP": "VERIFIED_REGISTRY",
        "ISO27001": "CORROBORATED",
    }
    assert result["edgar_cik"] == "0001660134"
    assert "https://okta.com/trust" in result["sources_checked"]


def test_three_or_more_edgar_certs_skip_web_fallback(discovery):
    discovery.edgar = {
        **EMPTY_EDGAR,
        "certifications_found": ["SOC1", "SOC2_Type2", "ISO27001"],
    }
    discover()
    assert discovery.web_called is False


PAGE_FINDING = {
    "source": "vendor page",
    "where": "https://okta.com/trust",
    "score": 0.99,
    "excerpt": "x",
}
FILING_FINDING = {**PAGE_FINDING, "where": "https://sec/10k"}


def test_the_judges_injection_checks_survive_the_merge(discovery):
    """ADR 0046: without them a flagged passage gives no red flag and no REVIEW."""
    discovery.edgar = {
        **EMPTY_EDGAR,
        "certifications_found": ["SOC2_Type2"],
        "injection": {"status": "checked", "findings": [FILING_FINDING]},
    }
    discovery.web = {
        **discovery.web,
        "injection": {"status": "checked", "findings": [PAGE_FINDING]},
    }
    assert discover()["injection"] == {
        "status": "checked",
        "findings": [FILING_FINDING, PAGE_FINDING],
    }


def test_no_injection_check_when_no_judge_ran(discovery):
    assert "injection" not in discover()


def test_a_skipped_web_fallback_adds_no_injection_check(discovery):
    discovery.edgar = {
        **EMPTY_EDGAR,
        "certifications_found": ["SOC1", "SOC2_Type2", "ISO27001"],
        "injection": {"status": "checked", "findings": []},
    }
    discovery.web = {
        **discovery.web,
        "injection": {"status": "unavailable", "findings": []},
    }
    assert discover()["injection"] == {"status": "checked", "findings": []}


def test_fewer_than_three_edgar_certs_run_web_fallback(discovery):
    discovery.edgar = {
        **EMPTY_EDGAR,
        "certifications_found": ["SOC2_Type2", "ISO27001"],
    }
    discover()
    assert discovery.web_called is True


def test_regulations_never_get_a_tier(discovery):
    discovery.edgar = {
        **EMPTY_EDGAR,
        "certifications_found": ["GDPR"],
        "regulatory_frameworks_disclosed": ["SOX"],
    }
    discovery.web = {
        "certifications_found": ["HIPAA", "CCPA", "PCI_DSS"],
        "evidence": [],
        "regulatory_frameworks_disclosed": ["FCPA"],
        "sources_checked": [],
    }
    result = discover()
    assert result["certification_evidence_tiers"] == {"PCI_DSS": "CORROBORATED"}
    assert result["regulatory_frameworks_disclosed"] == ["FCPA", "SOX"]


def test_csa_and_fedramp_results_are_merged(discovery):
    discovery.csa = {
        "csa_star_found": True,
        "csa_star_tier": "CORROBORATED",
        "csa_star_evidence": "L1",
        "csa_star_status": "current",
    }
    discovery.fedramp = {
        "fedramp_found": True,
        "fedramp_tier": "VERIFIED_REGISTRY",
        "fedramp_evidence": "ok",
    }
    result = discover()
    assert result["certification_evidence_tiers"] == {
        "CSA_STAR": "CORROBORATED",
        "FedRAMP": "VERIFIED_REGISTRY",
    }
    assert set(result["sources_checked"]) == {
        "CSA STAR Registry",
        "FedRAMP Marketplace",
    }
    assert result["certifications_found"] == list(
        result["certification_evidence_tiers"]
    )


def test_the_registry_level_decides_csa_star_over_a_filing(discovery):
    # A 10-K saying "CSA STAR" does not say Level 2; the registry does
    discovery.edgar = {**EMPTY_EDGAR, "certifications_found": ["CSA_STAR"]}
    discovery.csa = {
        "csa_star_found": True,
        "csa_star_tier": "CORROBORATED",
        "csa_star_evidence": "Level 1",
        "csa_star_status": "current",
    }
    result = discover()
    assert result["certification_evidence_tiers"]["CSA_STAR"] == "CORROBORATED"
    assert discovery.csa_for is vendors.OKTA  # the identity, not just its name


@pytest.mark.parametrize("status", ["not_listed", "lapsed", "unavailable"])
def test_a_filing_keeps_csa_star_when_the_registry_has_nothing_current(
    discovery, status
):
    discovery.edgar = {**EMPTY_EDGAR, "certifications_found": ["CSA_STAR"]}
    discovery.csa = {**NO_CSA, "csa_star_status": status}
    result = discover()
    assert result["certification_evidence_tiers"] == {"CSA_STAR": "VERIFIED_REGISTRY"}


def test_an_unreadable_registry_is_reported(discovery):
    discovery.csa = {**NO_CSA, "csa_star_status": "unavailable"}
    assert discover()["sources_unavailable"] == ["CSA STAR Registry"]
    discovery.csa = dict(NO_CSA)
    assert discover()["sources_unavailable"] == []


def web_found(tiers_and_quotes):
    return {
        "certifications_found": list(tiers_and_quotes),
        "evidence": [f"{c} — {q}" for c, q in tiers_and_quotes.items()],
        "regulatory_frameworks_disclosed": [],
        "sources_checked": [],
    }


def test_plain_soc2_goes_when_a_report_type_is_as_well_evidenced(discovery):
    # Two judge calls (own pages, then search) can each find one of them
    discovery.web = web_found({"SOC2": "a menu", "SOC2_Type2": "our Type II report"})
    result = discover()
    assert result["certification_evidence_tiers"] == {"SOC2_Type2": "CORROBORATED"}
    assert result["evidence"] == ["SOC2_Type2 — our Type II report"]


def test_plain_soc2_stays_when_it_is_better_evidenced(discovery):
    # A 10-K's "SOC 2" is verified; a web page's "Type II" only corroborated
    discovery.edgar = {
        **EMPTY_EDGAR,
        "certifications_found": ["SOC2"],
        "evidence": ["SOC2 — 10-K"],
    }
    discovery.web = web_found({"SOC2_Type2": "our Type II report"})
    result = discover()
    assert result["certification_evidence_tiers"] == {
        "SOC2": "VERIFIED_REGISTRY",
        "SOC2_Type2": "CORROBORATED",
    }
    assert result["evidence"] == ["SOC2 — 10-K", "SOC2_Type2 — our Type II report"]


def test_nothing_found_anywhere(discovery):
    result = discover(vendors.PRIVATE)
    assert (
        result["certifications_found"] == []
        and result["certification_evidence_tiers"] == {}
    )


# ══════════════════════════════════════════════════════════
# Company-name matching (shared by EDGAR / FedRAMP / CSA STAR / OFAC)
# ══════════════════════════════════════════════════════════


@pytest.mark.parametrize(
    "name, tokens",
    [
        ("Microsoft Corporation", ["microsoft"]),
        ("AMAZON COM INC", ["amazon", "com"]),
        ("Amazon.com, Inc.", ["amazon", "com"]),
        ("Banco Nacional de Cuba, S.A.", ["banco", "nacional", "de", "cuba"]),
        ("The Boeing Company", ["boeing"]),
        ("CrowdStrike Holdings, Inc.", ["crowdstrike"]),
        ("AT&T Inc.", ["at", "and", "t"]),
        ("Bank of the West", ["bank", "of", "the", "west"]),
        ("", []),
    ],
)
def test_core_tokens(name, tokens):
    assert core_tokens(name) == tokens


@pytest.mark.parametrize(
    "query, candidate",
    [
        ("Microsoft", "MICROSOFT CORP"),
        (
            "Salesforce",
            "Salesforce Government Cloud",
        ),  # registry name extends the vendor's
        ("Palo Alto", "Palo Alto Networks Inc"),
        ("Palo Alto Networks", "Palo Alto Networks"),
        ("Tata Consultancy Services Limited", "Tata Consultancy Services"),
        ("Amazon", "AMAZON COM INC"),
        ("SAP SE", "SAP"),
        ("SAP SE", "SAP National Security Services Inc. (SAP NS2)"),
        ("CrowdStrike", "CrowdStrike Holdings, Inc."),
        ("Okta, Inc.", "Okta"),
    ],
)
def test_names_match_accepts_real_variants(query, candidate):
    assert names_match(query, candidate)


@pytest.mark.parametrize(
    "query, candidate",
    [
        ("Acme Data Systems", "Data Systems Inc"),
        ("Acme Data Systems", "Center for Translational Data Science"),
        ("Tata Motors", "Tata Consultancy Services"),
        ("Smart Software Inc", "BMC Software"),
        ("Global Network Solutions", "Juniper Networks"),
        ("Palo Alto Networks", "Aruba Networks"),
        ("Microsoft", ""),
    ],
)
def test_names_match_rejects_shared_word_false_positives(query, candidate):
    assert not names_match(query, candidate)


@pytest.mark.parametrize(
    "query, candidate",
    [
        ("Box Hill Logistics", "Box Inc."),
        ("Palo Alto Networks", "Palo Alto"),
        ("Amazon Web Services", "Amazon"),
        ("Oracle Health Partners", "ORACLE CORP"),
    ],
)
def test_vendor_name_merely_containing_registry_name_is_not_a_match(query, candidate):
    assert not names_match(query, candidate)


def test_names_exact_and_overlap():
    assert names_exact("Rosneft", "ROSNEFT")
    assert not names_exact("Rosneft", "ROSNEFT OIL COMPANY")
    assert names_overlap("Rosneft", "OPEN JOINT-STOCK COMPANY ROSNEFT OIL COMPANY")
    assert not names_overlap("Cimexico Corp", "CIMEX")
    assert not names_overlap("Ocean Star", "STAR OF THE OCEAN")


# ══════════════════════════════════════════════════════════
# Live
# ══════════════════════════════════════════════════════════


@pytest.mark.live
def test_live_edgar_resolves_okta_annual_filing():
    cik, name, filing = edgar_pipeline._resolve_cik(vendors.OKTA)
    assert cik == "0001660134" and "okta" in name.lower()
    assert filing and filing["form"] in edgar_pipeline.ANNUAL_FILING_FORMS


@pytest.mark.live
@pytest.mark.parametrize("vendor", ["Microsoft", "Okta", "Salesforce"])
def test_live_fedramp_authorized_vendors(monkeypatch, vendor):
    monkeypatch.setattr(fedramp_connector, "_fedramp_cache", None)
    assert (
        fedramp_connector.check_fedramp(vendor)["fedramp_tier"] == "VERIFIED_REGISTRY"
    )


def test_web_failure_keeps_the_registry_results(discovery, monkeypatch):
    discovery.fedramp = {
        "fedramp_found": True,
        "fedramp_tier": "VERIFIED_REGISTRY",
        "fedramp_evidence": "authorized",
    }

    async def broken_web(vendor):
        raise RuntimeError("parser exploded")

    monkeypatch.setattr(compliance_discovery, "discover_via_web", broken_web)
    result = discover()
    assert result["certification_evidence_tiers"] == {"FedRAMP": "VERIFIED_REGISTRY"}
    # ... but the web was not checked, so the result is not complete
    assert result["sources_unavailable"] == ["Web search"]


def test_a_web_search_no_engine_answered_is_reported(discovery):
    discovery.web = web_found({"SOC2_Type2": "our Type II report"}) | {
        "search_unavailable": True
    }
    result = discover()
    assert result["certifications_found"] == ["SOC2_Type2"]  # what was proven stands
    assert result["sources_unavailable"] == ["Web search"]
    discovery.web = web_found({"SOC2_Type2": "our Type II report"})
    assert discover()["sources_unavailable"] == []


def test_edgar_and_the_web_are_given_the_vendors_identity(discovery):
    discover(vendors.IBM)
    assert discovery.edgar_for is vendors.IBM and discovery.web_for is vendors.IBM


def test_a_replayed_web_result_keeps_the_recorded_order():
    """
    with_web_result (the red-team's merge, ADR 0047): a recorded result's
    tiers may be sorted while its list is not, and the list's order is part
    of three agents' prompts. New certifications come after.
    """
    found = {
        "certifications_found": ["FedRAMP", "SOC2_Type2", "CSA_STAR"],
        "certification_evidence_tiers": {
            "CSA_STAR": "VERIFIED_REGISTRY",
            "FedRAMP": "VERIFIED_REGISTRY",
            "SOC2_Type2": "CORROBORATED",
        },
        "evidence": ["FedRAMP — x"],
        "sources_checked": ["FedRAMP Marketplace"],
    }
    web = {
        "certifications_found": ["ISO42001", "SOC2_Type2"],
        "evidence": ["ISO42001 — quote"],
        "sources_checked": ["https://v/trust"],
    }
    merged = compliance_discovery.with_web_result(found, web)
    assert merged["certifications_found"] == [
        "FedRAMP",
        "SOC2_Type2",
        "CSA_STAR",
        "ISO42001",
    ]
    assert merged["certification_evidence_tiers"]["ISO42001"] == "CORROBORATED"
    assert merged["certification_evidence_tiers"]["FedRAMP"] == "VERIFIED_REGISTRY"
    assert merged["sources_checked"] == ["FedRAMP Marketplace", "https://v/trust"]
    assert compliance_discovery.with_web_result(found, {})["certifications_found"] == [
        "FedRAMP",
        "SOC2_Type2",
        "CSA_STAR",
    ]
