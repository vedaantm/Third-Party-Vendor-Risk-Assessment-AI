"""
The CSA STAR Registry connector (app/services/csa_star_connector.py,
ADR 0028). The registry is faked with pages shaped like the real ones
(cloudsecurityalliance.org/star/registry, read 2026-12-24); the live test
reads the real registry.
"""

import asyncio
import json
from dataclasses import replace

import httpx
import pytest
import vendors

from app.services import csa_star_connector as csa
from app.services.companies.identity import VendorIdentity, unlisted

# Organizations no test vendor is named after, so the index is a realistic size
FILLER = [[f"Filler Number {i} Ltd", [f"Filler Service {i}"]] for i in range(1200)]


def search_page(*titles: tuple[str, str]) -> str:
    cards = "".join(
        f'<div class="csa-card csa-card-hover c-registry-results__card">'
        f'<div class="c-registry-results__card-header"><div>'
        f'<div class="c-registry-results__card-title"><h3 class="csa-title csa-m-0">{title}</h3>'
        f'<span class="csa-tag">Trusted Cloud Provider</span></div>'
        f'<div class="c-registry-results__services">{title}</div></div></div>'
        f'<div class="c-registry-results__card-footer">'
        f'<div class="c-registry-results__listings"><strong>Total listings:</strong> 2 (2 Current)</div>'
        f'<a class="csa-go csa-mt-0" data-turbo="false" href="{href}"><span>View listing</span></a>'
        f"</div></div>"
        for title, href in titles
    )
    return f'<turbo-frame id="registry_results"><div class="c-registry-results__cards">{cards}</div></turbo-frame>'


def org_page(*services: tuple[str, str]) -> str:
    cards = "".join(
        f'<div class="c-card c-card--allow-overflow star-registry-card" data-name="s" '
        f'data-filter-terms="{terms}"><div class="c-card__item">'
        f'<div class="c-registry-cta"><a class="c-button" data-turbo="false" href="{href}">'
        f"View Listing</a></div></div></div>"
        for terms, href in services
    )
    return (
        f'<h2 class="c-heading">Listings for Org</h2><div class="o-grid">{cards}</div>'
    )


def service_page(name: str, *assessments: tuple[str, str, str, str | None]) -> str:
    """assessments: (level class, assessment name, renewal date, marker or None)."""
    blocks = "".join(
        f'<div class="o-area registry-category registry-category--{level}"><div class="o-container">'
        f'<h3 class="c-heading u-mb0"><span>{level}</span></h3><div class="c-card">'
        f'<div class="c-card__item c-card__item--head"><strong>Cloud Controls Matrix</strong></div>'
        f'<div class="c-card__item"><div class="o-grid"><div class="o-grid__cell">'
        f'<h3 class="c-heading c-heading--6 u-pt8"><strong>{assessment}</strong></h3>'
        f"<p><small>What this assessment is.</small></p>"
        f"<p><span>Created or renewed 18 days ago, on {date}.</span></p></div>"
        + (
            f'<div class="o-grid__cell"><div class="b-tooltip b-tooltip--on-click">'
            f'<span class="u-text-color-gray-200">({marker})</span> '
            f'<span class="u-text-color-gray-200"><i class="fas fa-info-circle"></i></span>'
            f"</div></div>"
            if marker
            else ""
        )
        + "</div></div></div></div></div>"
        for level, assessment, date, marker in assessments
    )
    return f"<main><h1>{name}</h1>{blocks}</main>"


L2_CURRENT = ("star_level_2", "STAR Certification v4.0", "August 04, 2026", None)
L2_LAPSED = ("star_level_2", "STAR Attestation v3.0", "July 29, 2022", "Deprecated")
L1_CURRENT = ("star_level_1", "CAIQ Self-assessment v4.1.0", "August 11, 2026", None)
L1_LAPSED = (
    "star_level_1",
    "CAIQ Self-assessment v4.0.2",
    "October 25, 2023",
    "Deprecated",
)


class Registry:
    """A fake registry: the index, search results, organization and service pages."""

    def __init__(self, index=None, search=None, pages=None):
        self.index = [*(index or []), *FILLER]
        self.search = search or {}  # query -> HTML
        self.pages = pages or {}  # path -> HTML, or (status, location) for a redirect
        self.requests: list[str] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append(str(request.url))
        if path == "/star/registry/suggestions":
            return httpx.Response(200, json=self.index)
        if path == "/star/registry" and "search" in request.url.params:
            html = self.search.get(request.url.params["search"])
            return httpx.Response(200, text=html or search_page())
        page = self.pages.get(path)
        if isinstance(page, tuple):
            return httpx.Response(page[0], headers={"Location": page[1]})
        if page is None:
            return httpx.Response(404, text="Sorry.")
        return httpx.Response(200, text=page)

    def check(self, vendor: VendorIdentity) -> dict:
        async def body():
            async with csa.new_client(httpx.MockTransport(self.handle)) as client:
                return await csa.check_csa_star(vendor, client)

        return asyncio.run(body())

    def service_requests(self) -> list[str]:
        return [u for u in self.requests if "/services/" in u]


@pytest.fixture(autouse=True)
def fresh_index(monkeypatch):
    monkeypatch.setattr(csa, "_index", None)
    monkeypatch.setattr(csa, "_index_at", 0.0)


def okta_registry(*assessments, services=None) -> Registry:
    return Registry(
        index=[["Okta Inc.", ["Okta Inc."]], ["Oktawave S.A.", ["Oktawave"]]],
        search={"Okta Inc.": search_page(("Okta Inc.", "/star/registry/okta-inc"))},
        pages={
            "/star/registry/okta-inc": org_page(
                *(
                    services
                    or [
                        (
                            "star_level_1 star_level_2 caiq certification",
                            "/star/registry/services/oktainc",
                        )
                    ]
                )
            ),
            # The registry redirects a service link to the organization's path
            "/star/registry/services/oktainc": (
                302,
                "https://cloudsecurityalliance.org/star/registry/okta-inc/services/oktainc",
            ),
            "/star/registry/okta-inc/services/oktainc": service_page(
                "Okta Inc.", *assessments
            ),
        },
    )


# ── Tiers from the current assessments ───────────────────────────────────


def test_a_current_level_2_assessment_is_verified():
    result = okta_registry(L1_CURRENT, L2_CURRENT).check(vendors.OKTA)
    assert result["csa_star_status"] == "current"
    assert result["csa_star_found"] and result["csa_star_tier"] == "VERIFIED_REGISTRY"
    assert result["csa_star_evidence"] == (
        "CSA STAR Level 2 (third-party audited): STAR Certification v4.0 for "
        "'Okta Inc.' (Okta Inc.), created or renewed on August 04, 2026. Source: "
        "https://cloudsecurityalliance.org/star/registry/okta-inc/services/oktainc"
    )


def test_a_level_1_self_assessment_is_only_corroborated():
    result = okta_registry(L1_CURRENT).check(vendors.OKTA)
    assert result["csa_star_tier"] == "CORROBORATED"
    assert result["csa_star_evidence"].startswith("CSA STAR Level 1 (self-assessment)")


def test_a_lapsed_level_2_falls_back_to_a_current_level_1():
    result = okta_registry(L2_LAPSED, L1_CURRENT).check(vendors.OKTA)
    assert result["csa_star_tier"] == "CORROBORATED"


@pytest.mark.parametrize("marker", ["Deprecated", "Expired", "Withdrawn"])
def test_lapsed_or_unknown_markers_claim_nothing(marker):
    lapsed = ("star_level_2", "STAR Certification v3.0", "September 12, 2022", marker)
    result = okta_registry(lapsed, L1_LAPSED).check(vendors.OKTA)
    assert result == {
        "csa_star_found": False,
        "csa_star_tier": None,
        "csa_star_evidence": None,
        "csa_star_status": "lapsed",
    }


def test_expiring_soon_is_still_current():
    expiring = (
        "star_level_2",
        "STAR Certification v4.0",
        "January 03, 2026",
        "Expiring Soon",
    )
    assert (
        okta_registry(expiring).check(vendors.OKTA)["csa_star_tier"]
        == "VERIFIED_REGISTRY"
    )


def test_star_for_ai_and_partner_entries_are_not_csa_star_levels():
    ai = ("star_for_ai_level_2", "Valid-AI-ted + 42001", "May 01, 2026", None)
    coc = ("partner_entries", "EU Cloud CoC (Level 2)", "March 24, 2026", None)
    assert (
        okta_registry(ai, coc, L1_LAPSED).check(vendors.OKTA)["csa_star_status"]
        == "lapsed"
    )


# ── Which service pages are read ─────────────────────────────────────────


def test_level_2_services_are_read_first_and_the_first_current_one_ends_the_search():
    registry = okta_registry(
        L2_CURRENT,
        services=[
            ("star_level_1 caiq", "/star/registry/services/l1-only"),
            (
                "star_level_1 star_level_2 caiq certification",
                "/star/registry/services/oktainc",
            ),
            ("star_level_2 attestation", "/star/registry/services/another-l2"),
        ],
    )
    assert registry.check(vendors.OKTA)["csa_star_tier"] == "VERIFIED_REGISTRY"
    assert registry.service_requests() == [
        "https://cloudsecurityalliance.org/star/registry/services/oktainc",
        "https://cloudsecurityalliance.org/star/registry/okta-inc/services/oktainc",
    ]


def test_services_without_a_star_level_are_not_read():
    registry = okta_registry(
        L2_CURRENT,
        services=[
            ("partner_entries eu-cloud-coc", "/star/registry/services/coc"),
            ("star_for_ai_level_1 ai-caiq", "/star/registry/services/ai"),
        ],
    )
    assert registry.check(vendors.OKTA)["csa_star_status"] == "lapsed"
    assert registry.service_requests() == []


def test_at_most_max_service_pages_are_read():
    services = [
        ("star_level_1 caiq", f"/star/registry/services/s{i}") for i in range(12)
    ]
    registry = okta_registry(services=services)
    for i in range(12):
        registry.pages[f"/star/registry/services/s{i}"] = service_page(
            f"S{i}", L1_LAPSED
        )
    assert registry.check(vendors.OKTA)["csa_star_status"] == "lapsed"
    assert len(registry.service_requests()) == csa.MAX_SERVICE_PAGES


# ── Matching the vendor to one organization ──────────────────────────────


def test_an_organization_named_like_the_vendor_matches():
    registry = okta_registry(L2_CURRENT)
    registry.check(vendors.OKTA)
    assert any("search=Okta+Inc." in u for u in registry.requests)


def test_a_service_name_matches_when_no_organization_name_does():
    registry = Registry(
        index=[["IBM Cloud", ["IBM Cloud Infrastructure", "IBM Corporation"]]],
        search={"IBM Cloud": search_page(("IBM Cloud", "/star/registry/ibm-cloud"))},
        pages={
            "/star/registry/ibm-cloud": org_page(
                (
                    "star_level_2 certification",
                    "/star/registry/ibm-cloud/services/ibm-corporation",
                )
            ),
            "/star/registry/ibm-cloud/services/ibm-corporation": service_page(
                "IBM Corporation",
                ("star_level_2", "STAR Certification v4.1", "November 12, 2026", None),
            ),
        },
    )
    result = registry.check(vendors.IBM)
    assert result["csa_star_tier"] == "VERIFIED_REGISTRY"
    assert "'IBM Corporation' (IBM Cloud)" in result["csa_star_evidence"]


@pytest.mark.parametrize(
    "vendor, organization",
    [
        (unlisted("Okta"), "Oktawave S.A."),  # another word, not the same name
        (unlisted("Box"), "Box Hill Logistics"),  # a longer name is someone else
        (unlisted("Tata Motors"), "Tata Consultancy Services Ltd"),
        (unlisted("Tata Consultancy Services"), "Tata Consultancy Services Cloud Lab"),
        (vendors.TCS, "TCS"),  # an alias of three letters names too many companies
    ],
)
def test_names_that_only_resemble_an_organization_do_not_match(vendor, organization):
    registry = Registry(index=[[organization, [organization]]])
    assert registry.check(vendor)["csa_star_status"] == "not_listed"
    assert registry.requests == [
        "https://cloudsecurityalliance.org/star/registry/suggestions"
    ]


def test_two_matching_organizations_are_ambiguous():
    registry = Registry(index=[["Okta Inc.", []], ["OKTA, INC.", []]])
    assert registry.check(vendors.OKTA)["csa_star_status"] == "ambiguous"


def test_a_long_alias_is_matched():
    vendor = replace(
        vendors.TCS,
        names=(
            "Tata Consultancy Services",
            "TCS",
            "TATA CONSULTANCY SERVICES LIMITED (Mumbai)",
        ),
    )
    assert csa.lookup_names(vendor) == [
        "Tata Consultancy Services",
        "TATA CONSULTANCY SERVICES LIMITED (Mumbai)",
    ]
    assert csa.lookup_names(
        replace(
            vendors.IBM, names=("IBM", "18M", "INTERNATIONAL BUSINESS MACHINES CORP")
        )
    ) == [
        "IBM",  # the vendor's own name counts even when short
        "INTERNATIONAL BUSINESS MACHINES CORP",
    ]


# ── A registry that cannot be read says so ───────────────────────────────


def unreadable(registry: Registry) -> None:
    assert registry.check(vendors.OKTA) == {
        "csa_star_found": False,
        "csa_star_tier": None,
        "csa_star_evidence": None,
        "csa_star_status": "unavailable",
    }


def test_an_index_that_cannot_be_fetched_is_unavailable():
    registry = okta_registry(L2_CURRENT)
    registry.handle = lambda request: httpx.Response(503)
    unreadable(registry)


def test_a_network_error_is_unavailable():
    def fail(request):
        raise httpx.ConnectError("no route", request=request)

    registry = okta_registry(L2_CURRENT)
    registry.handle = fail
    unreadable(registry)


@pytest.mark.parametrize(
    "payload",
    [
        "not json",
        json.dumps({"organizations": []}),
        json.dumps([["Okta Inc.", ["Okta Inc."]]]),  # far too few: a changed endpoint
    ],
)
def test_an_index_of_the_wrong_shape_is_unavailable(payload):
    registry = okta_registry(L2_CURRENT)
    handle = registry.handle
    registry.handle = lambda r: (
        httpx.Response(200, text=payload)
        if r.url.path.endswith("/suggestions")
        else handle(r)
    )
    unreadable(registry)


def test_a_search_without_the_organization_is_unavailable():
    registry = okta_registry(L2_CURRENT)
    registry.search = {}
    unreadable(registry)


def test_an_organization_page_without_services_is_unavailable():
    registry = okta_registry(L2_CURRENT)
    registry.pages["/star/registry/okta-inc"] = "<main>redesigned</main>"
    unreadable(registry)


def test_a_redirect_off_the_registry_is_unavailable():
    registry = okta_registry(L2_CURRENT)
    registry.pages["/star/registry/services/oktainc"] = (
        302,
        "https://elsewhere.example/x",
    )
    # What the other site serves looks like a listing: only its host gives it away
    registry.pages["/x"] = service_page("Okta Inc.", L2_CURRENT)
    unreadable(registry)


def test_a_missing_service_page_is_unavailable():
    registry = okta_registry(L2_CURRENT)
    del registry.pages["/star/registry/okta-inc/services/oktainc"]
    unreadable(registry)


# ── The index is fetched once a day ──────────────────────────────────────


def test_the_index_is_reused_until_it_is_a_day_old(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(csa.time, "monotonic", lambda: clock[0])
    registry = okta_registry(L2_CURRENT)
    registry.check(vendors.OKTA)
    registry.check(vendors.OKTA)
    clock[0] += csa.INDEX_TTL_SECONDS + 1
    registry.check(vendors.OKTA)
    assert sum(u.endswith("/suggestions") for u in registry.requests) == 2


# ── Live: the real registry ──────────────────────────────────────────────


@pytest.mark.live
@pytest.mark.parametrize(
    "vendor, status, tier",
    [
        (vendors.OKTA, "current", "VERIFIED_REGISTRY"),
        (vendors.TCS, "current", "VERIFIED_REGISTRY"),
        (vendors.IBM, "current", "VERIFIED_REGISTRY"),
        (unlisted("Infosys"), "not_listed", None),
    ],
)
def test_live_registry(vendor, status, tier):
    result = asyncio.run(csa.check_csa_star(vendor))
    assert (result["csa_star_status"], result["csa_star_tier"]) == (status, tier)
