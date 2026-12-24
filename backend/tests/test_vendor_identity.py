"""
Which company an evaluation is about (ADR 0024): the identity built from
the user's pick, POST /evaluate's rules for it, and the collectors that
read their identifiers from it instead of searching by name.
"""

import asyncio
import dataclasses
from types import SimpleNamespace

import pytest
import vendors
from test_api import CLIENT_PROFILE, _session, call, fetch
from test_companies import gleif_answers, gleif_record, records, write

from app.api import routes
from app.db.models import AuditEvent, Evaluation, Job
from app.services import companies, scraper
from app.services.companies import identity
from app.services.companies.directory import Entry, host, primary_website
from app.services.companies.identity import VendorIdentity


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def Session(db_url, monkeypatch):
    yield from _session(db_url, monkeypatch)


@pytest.fixture(autouse=True)
def pipeline_calls(monkeypatch):
    """The endpoint is tested here; the pipeline runs only where a test runs it."""
    calls = []

    async def record(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(routes, "_run_evaluation_pipeline", record)
    return calls


@pytest.fixture
def directory(Session):
    write(
        Session, records()
    )  # IBM, TCS, The Container Store, T-Bank, Infosys (SEC) ...


def evaluate(vendor_name, company_id=None, **extra):
    body = {"vendor_name": vendor_name, "client_profile": CLIENT_PROFILE, **extra}
    if company_id is not None:
        body["company_id"] = company_id
    return call("POST", "/api/v1/evaluate", json=body)


# ── The identity ──────────────────────────────────────────────────────────────


def entry(**kw):
    base = {
        "company_id": "wd:Q37156",
        "name": "IBM",
        "names": ("IBM", "International Business Machines"),
        "country": "US",
        "cik": "0000051143",
        "lei": None,
        "websites": (
            "https://www.ibm.com/in-en",
            "https://www.ibm.com/",
            "http://ibm.co/x",
        ),
        "listings": (
            {
                "ticker": "6680",
                "exchange_id": "Q217475",
                "exchange": "Tokyo Stock Exchange",
                "yahoo_symbol": "6680.T",
            },
            {
                "ticker": "IBM",
                "exchange_id": "Q13677",
                "exchange": "New York Stock Exchange",
                "yahoo_symbol": "IBM",
            },
        ),
    }
    return Entry(**{**base, **kw})


def test_a_listed_identity_carries_the_directorys_identifiers():
    v = identity.listed(entry())
    assert (v.kind, v.company_id, v.cik) == ("listed", "wd:Q37156", "0000051143")
    # Home exchange first (ADR 0023): NYSE for a US company, not Tokyo
    assert (v.yahoo_symbol, v.ticker, v.exchange) == (
        "IBM",
        "IBM",
        "New York Stock Exchange",
    )
    assert v.domain == "ibm.co"  # the shortest host of its websites


def test_the_website_is_chosen_by_a_fixed_rule_whatever_the_order():
    sites = ("https://www.ibm.com/in-en", "https://www.ibm.com/", "ftp://ibm.org")
    for order in (sites, tuple(reversed(sites))):
        assert primary_website(entry(websites=order)) == "https://www.ibm.com/"
    assert primary_website(entry(websites=("not a url",))) is None


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://www.Okta.com/trust", "okta.com"),
        ("http://okta.com", "okta.com"),
        ("okta.com", None),  # no scheme: not a web address
        ("ftp://okta.com", None),
        ("https://localhost/", None),
        ("https://[::1", None),
    ],
)
def test_host(url, expected):
    assert host(url) == expected


def test_an_unlisted_identity_has_no_identifiers():
    v = identity.unlisted("  Vanta  Inc ")
    assert (v.kind, v.name, v.company_id) == ("unlisted", "Vanta Inc", None)
    assert (v.yahoo_symbol, v.cik, v.domain) == (None, None, None)
    assert v.cache_key == "unlisted:vanta"


def test_cache_keys_tell_companies_of_one_name_apart():
    store = VendorIdentity(
        kind="listed", name="TCS", company_id="wd:Q7727445", names=("TCS",)
    )
    assert vendors.TCS.cache_key != store.cache_key  # two companies called "TCS"


def test_is_named_ignores_case_punctuation_and_legal_suffixes():
    assert vendors.IBM.is_named("international business machines corp.")
    assert vendors.OKTA.is_named("OKTA, INC.")
    assert not vendors.IBM.is_named("IBM Credit")
    assert not vendors.IBM.is_named("")


def test_an_identity_round_trips_and_rejects_impossible_states():
    assert VendorIdentity.from_dict(vendors.IBM.as_dict()) == vendors.IBM
    with pytest.raises(ValueError, match="kind"):
        VendorIdentity(kind="guessed", name="X")
    with pytest.raises(ValueError, match="company_id"):
        VendorIdentity(kind="listed", name="X")
    with pytest.raises(ValueError, match="company_id"):
        VendorIdentity(kind="unlisted", name="X", company_id="wd:Q1")


def test_a_registered_identity_comes_from_gleif():
    company = {
        "company_id": "lei:VGRQXHF3J8VDLUA7XE92",
        "name": "ACME GMBH",
        "also_known_as": ["Acme"],
        "country": "DE",
        "lei": "VGRQXHF3J8VDLUA7XE92",
    }
    v = identity.registered(company)
    assert (v.kind, v.names, v.country, v.yahoo_symbol) == (
        "registered",
        ("ACME GMBH", "Acme"),
        "DE",
        None,
    )


# ── identify(): never a guess ─────────────────────────────────────────────────


def identify(Session, name, company_id):
    async def go():
        async with Session() as s:
            return await companies.identify(s, name, company_id)

    return run(go())


def test_the_chosen_company_is_used(Session, directory):
    v = identify(Session, "International Business Machines", "wd:Q37156")
    assert (v.company_id, v.yahoo_symbol, v.cik) == ("wd:Q37156", "IBM", "0000051143")
    assert v.name == "International Business Machines"  # the name the caller gave


def test_a_name_that_matches_listed_companies_needs_a_choice(Session, directory):
    with pytest.raises(companies.ChoiceRequired) as e:
        identify(Session, "TCS", None)
    assert {c["company_id"] for c in e.value.candidates} == {
        "wd:Q13227919",
        "wd:Q7727445",
        "wd:Q4457878",
    }
    # One match is still a choice: it may be another company of that name
    with pytest.raises(companies.ChoiceRequired) as one:
        identify(Session, "IBM", None)
    assert [c["company_id"] for c in one.value.candidates] == ["wd:Q37156"]


def test_a_name_no_listed_company_has_is_unlisted(Session, directory):
    v = identify(Session, "Vanta", None)
    assert (v.kind, v.company_id) == ("unlisted", None)


def test_unlisted_can_be_chosen_for_any_name(Session, directory):
    assert identify(Session, "IBM", identity.UNLISTED).kind == "unlisted"


def test_an_unknown_id_or_another_companys_name_is_refused(Session, directory):
    with pytest.raises(companies.UnknownCompany):
        identify(Session, "IBM", "wd:Q999")
    with pytest.raises(companies.NameMismatch, match="not a name of IBM"):
        identify(Session, "Okta", "wd:Q37156")


def test_nothing_is_identified_before_the_directory_is_loaded(Session):
    with pytest.raises(companies.DirectoryNotReady):
        identify(Session, "IBM", None)
    with pytest.raises(companies.DirectoryNotReady):
        identify(Session, "IBM", "wd:Q37156")
    assert identify(Session, "IBM", identity.UNLISTED).kind == "unlisted"


def test_an_lei_is_looked_up_in_gleif(Session, directory, monkeypatch):
    gleif_answers(monkeypatch, gleif_record("5493001KJTIIGC8Y1R12", "VANTA INC."))
    v = identify(Session, "Vanta Inc", "lei:5493001KJTIIGC8Y1R12")
    assert (v.kind, v.lei, v.yahoo_symbol) == (
        "registered",
        "5493001KJTIIGC8Y1R12",
        None,
    )


# ── POST /evaluate ────────────────────────────────────────────────────────────


def test_evaluate_runs_on_the_chosen_company(Session, directory, pipeline_calls):
    resp = evaluate("IBM", "wd:Q37156")
    assert resp.status_code == 202
    [queued] = pipeline_calls
    vendor = queued["vendor"]
    assert (vendor.company_id, vendor.yahoo_symbol, vendor.cik) == (
        "wd:Q37156",
        "IBM",
        "0000051143",
    )
    assert resp.json()["vendor_identity"]["company_id"] == "wd:Q37156"
    [event] = fetch(Session, AuditEvent, action="evaluation.requested")
    assert (event.details["company_id"], event.details["identity_kind"]) == (
        "wd:Q37156",
        "listed",
    )


def test_evaluate_without_a_choice_returns_the_candidates(
    Session, directory, pipeline_calls
):
    resp = evaluate("TCS")
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["error"] == "company_choice_required"
    assert len(detail["candidates"]) == 3 and "unlisted" in detail["message"]
    assert (
        pipeline_calls == [] and fetch(Session, Job) == []
    )  # nothing started, nothing spent


def test_evaluate_a_name_no_listed_company_has_as_unlisted(
    Session, directory, pipeline_calls
):
    assert evaluate("Vanta").status_code == 202
    assert pipeline_calls[0]["vendor"].kind == "unlisted"


@pytest.mark.parametrize(
    "company_id, status",
    [
        ("wd:Q999", 422),  # well formed, no such company
        ("Q37156", 422),  # not an id
        ("wd:Q37156; drop", 422),
        ("lei:short", 422),
    ],
)
def test_evaluate_refuses_a_bad_company_id(
    Session, directory, pipeline_calls, company_id, status
):
    resp = evaluate("IBM", company_id)
    assert resp.status_code == status
    assert pipeline_calls == []


def test_evaluate_refuses_a_name_that_is_not_the_chosen_companys(Session, directory):
    resp = evaluate("Okta", "wd:Q37156")
    assert resp.status_code == 422
    [error] = resp.json()["detail"]
    assert (
        error["loc"] == ["body", "company_id"] and "not a name of IBM" in error["msg"]
    )


def test_evaluate_waits_for_the_directory(Session, pipeline_calls):
    resp = evaluate("IBM")
    assert resp.status_code == 503 and resp.headers["Retry-After"] == "300"
    assert evaluate("IBM", "unlisted").status_code == 202  # needs no directory


def test_evaluate_says_when_gleif_is_down(Session, directory):
    resp = evaluate(
        "Vanta Inc", "lei:5493001KJTIIGC8Y1R12"
    )  # conftest: GLEIF unreachable
    assert resp.status_code == 503


@pytest.mark.parametrize("name", ["", "   ", "x" * 201])
def test_evaluate_refuses_an_empty_or_overlong_vendor_name(Session, name):
    assert evaluate(name, "unlisted").status_code == 422


def test_an_unlisted_vendors_website_is_where_its_trust_pages_are_read(
    Session, pipeline_calls
):
    assert (
        evaluate(
            "Vanta", "unlisted", vendor_website="https://www.vanta.com/"
        ).status_code
        == 202
    )
    assert pipeline_calls[0]["vendor"].domain == "vanta.com"


@pytest.mark.parametrize("website", ["vanta", "ftp://vanta.com", "javascript:alert(1)"])
def test_a_vendor_website_must_be_a_web_address(Session, website):
    assert evaluate("Vanta", "unlisted", vendor_website=website).status_code == 422


def test_a_website_cannot_replace_the_directorys(Session, directory, pipeline_calls):
    resp = evaluate("IBM", "wd:Q37156", vendor_website="https://ibm-security.example")
    assert resp.status_code == 422
    assert "ibm.com" in resp.json()["detail"][0]["msg"]
    # The same website is no change
    assert (
        evaluate("IBM", "wd:Q37156", vendor_website="https://www.ibm.com").status_code
        == 202
    )


# ── Collectors read the identity's identifiers ────────────────────────────────


def fake_yf(info, asked):
    ticker = SimpleNamespace(info=info, financials=None)
    return SimpleNamespace(Ticker=lambda symbol: asked.append(symbol) or ticker)


def test_financials_come_from_the_vendors_own_symbol(monkeypatch):
    asked = []
    info = {"longName": "International Business Machines Corporation", "ebitda": 1.5e10}
    monkeypatch.setattr(scraper, "yf", fake_yf(info, asked))
    data = scraper._scrape_yfinance(vendors.IBM)
    # The acronym agrees through IBM's other names: the old check emptied this
    assert data["ebitda"] == 1.5e10 and asked == ["IBM"]


def test_a_symbol_yahoo_names_otherwise_is_not_used(monkeypatch):
    info = {"longName": "Ibex Mining Ltd", "ebitda": 1.0}
    monkeypatch.setattr(scraper, "yf", fake_yf(info, []))
    assert scraper._scrape_yfinance(vendors.IBM) == {}


def test_an_unlisted_vendor_is_never_looked_up_on_yahoo(monkeypatch):
    def must_not_run(symbol):
        raise AssertionError("Yahoo was asked")

    monkeypatch.setattr(scraper, "yf", SimpleNamespace(Ticker=must_not_run))
    monkeypatch.setattr(scraper.requests, "get", must_not_run)
    assert scraper._scrape_yfinance(vendors.PRIVATE) == {}
    assert scraper._scrape_revenue_macrotrends(vendors.PRIVATE) == {}


@pytest.mark.parametrize(
    "info, currency",
    [
        ({"financialCurrency": "JPY", "currency": "JPY"}, "JPY"),
        ({"financialCurrency": "INR"}, "INR"),
        ({"currency": "KRW"}, "KRW"),  # no statement currency: the quote's
        ({"financialCurrency": "USD"}, None),
        ({}, None),
    ],
)
def test_the_currency_is_the_one_yahoo_reports(monkeypatch, info, currency):
    monkeypatch.setattr(
        scraper,
        "yf",
        fake_yf({"longName": "Tata Consultancy Services Limited", **info}, []),
    )
    data = scraper._scrape_yfinance(vendors.TCS)
    assert data.get("currency") == currency
    assert ("currency_note" in data) is (currency is not None)


def test_macrotrends_is_only_asked_for_a_us_listing(monkeypatch):
    asked = []

    def get(url, **kw):
        asked.append(url)
        return SimpleNamespace(status_code=404, text="")

    monkeypatch.setattr(scraper.requests, "get", get)
    scraper._scrape_revenue_macrotrends(vendors.TCS)  # TCS.NS
    assert asked == []
    scraper._scrape_revenue_macrotrends(vendors.IBM)
    assert asked and "/IBM/" in asked[0]


# ── The pipeline keeps the identity ───────────────────────────────────────────


def test_an_evaluation_row_stores_its_identity(Session):
    from test_api import ORG, add_rows

    add_rows(
        Session,
        Evaluation(
            org_id=ORG,
            vendor_name="IBM",
            company_name="Buyer",
            evaluation_id="e-1",
            vendor_identity=vendors.IBM.as_dict(),
        ),
    )
    [row] = fetch(Session, Evaluation, evaluation_id="e-1")
    assert row.to_dict()["vendor_identity"]["company_id"] == "wd:Q37156"


def test_a_replaced_identity_keeps_its_names():
    v = dataclasses.replace(vendors.IBM, name="International Business Machines")
    assert v.is_named("IBM") and v.cache_key == "wd:Q37156"


def test_text_of_legal_words_only_names_no_company():
    # "Group" and "Inc" both normalise to nothing: that is not a match
    group = VendorIdentity(
        kind="listed", name="Group", company_id="wd:Q1", names=("Group",)
    )
    assert not group.is_named("Inc.")
