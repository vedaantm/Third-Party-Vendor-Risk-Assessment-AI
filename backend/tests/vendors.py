"""Vendor identities for tests (ADR 0024), shaped as the directory gives them."""

from app.services.companies.identity import VendorIdentity, unlisted

OKTA = VendorIdentity(
    kind="listed",
    name="Okta",
    company_id="wd:Q55627388",
    names=("Okta", "Okta, Inc.", "OKTA, INC."),
    country="US",
    yahoo_symbol="OKTA",
    exchange="Nasdaq",
    ticker="OKTA",
    cik="0001660134",
    domain="okta.com",
)
IBM = VendorIdentity(
    kind="listed",
    name="IBM",
    company_id="wd:Q37156",
    names=(
        "IBM",
        "International Business Machines",
        "INTERNATIONAL BUSINESS MACHINES CORP",
    ),
    country="US",
    yahoo_symbol="IBM",
    exchange="New York Stock Exchange",
    ticker="IBM",
    cik="0000051143",
    domain="ibm.com",
)
TCS = VendorIdentity(
    kind="listed",
    name="Tata Consultancy Services",
    company_id="wd:Q13227919",
    names=("Tata Consultancy Services", "TCS"),
    country="IN",
    yahoo_symbol="TCS.NS",
    exchange="National Stock Exchange of India",
    ticker="TCS",
    domain="tcs.com",
)
PRIVATE = unlisted("Private Startup")
