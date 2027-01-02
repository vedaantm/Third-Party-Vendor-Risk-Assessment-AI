"""
Certification discovery from the vendor's own pages
(app/services/certs/web.py and search.py, ADR 0020): trust pages first,
one hop of compliance links, search only when those name too little,
then the judge. Fetching, search and the judge are faked.
"""

import asyncio
import dataclasses
from types import SimpleNamespace

import httpx
import pytest
import vendors

from app.services.certs import fetch, web
from app.services.certs import search as search_module
from app.services.certs.fetch import FetchedPage
from app.services.companies.identity import unlisted
from app.settings import settings


class FakeFetcher:
    """URL -> FetchedPage (or a redirect target's page); everything else fails."""

    def __init__(self, pages):
        self.pages, self.requested, self.visited = pages, [], []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def fetch_many(self, urls):
        got = []
        for url in urls:
            self.requested.append(url)
            page = self.pages.get(url)
            if page and page.url not in [p.url for p in got]:
                got.append(page)
                self.visited.append(page.url)
        return got


def fp(url, text, links=()):
    return FetchedPage(url, text, list(links))


@pytest.fixture
def env(monkeypatch):
    state = SimpleNamespace(
        domain="vendor.example",
        searches=[],
        results={},
        judged=None,
        judgements=[],
        verdicts=[],  # verdicts: what each judge call verifies, in order
        badge_pages=[],  # the trust pages each judge call was given
    )

    monkeypatch.setattr(web, "company_domain", lambda vendor: state.domain)

    async def search(query):
        state.searches.append(query)
        return state.results.get(query, [])

    monkeypatch.setattr(web, "search", search)

    async def judge_pages(vendor, pages, badge_pages=frozenset()):
        state.badge_pages.append(badge_pages)
        state.judged = (vendor, [p.url for p in pages])
        state.judgements.append([p.url for p in pages])
        verdict = state.verdicts.pop(0) if state.verdicts else ["judged"]
        return {
            "certifications_found": verdict,
            "evidence": [f"{c} — quote" for c in verdict],
            "sources_checked": [p.url for p in pages],
        }

    monkeypatch.setattr(web, "judge_pages", judge_pages)
    return state


def discover(fetcher, name="Vendor Inc"):
    return asyncio.run(web.discover_via_web(unlisted(name), fetcher=fetcher))


TRUST = "https://trust.vendor.example/"
RICH = "Certifications: SOC 2 Type II, ISO 27001, PCI DSS Level 1 and ISO 27701."


THREE = ["SOC2_Type2", "ISO27001", "PCI_DSS"]


def test_trust_pages_that_list_certifications_need_no_search(env):
    env.verdicts = [THREE]
    f = FakeFetcher({TRUST: fp(TRUST, RICH)})
    assert discover(f)["certifications_found"] == THREE
    assert env.searches == []
    assert env.judged == ("Vendor Inc", [TRUST])
    assert f.requested[:10] == web.trust_page_urls("vendor.example")


def test_compliance_links_on_trust_pages_are_followed_once(env, monkeypatch):
    monkeypatch.setattr(web, "MAX_LINKED_PAGES", 2)
    links = [
        ("https://www.vendor.example/legal/soc-reports", "Compliance"),
        ("https://www.vendor.example/blog/what-soc2-means", "SOC 2 explained"),
        ("https://other.example/compliance", "Compliance"),
        ("https://www.vendor.example/security/iso-27001", "ISO"),
        ("https://www.vendor.example/certifications/pci", "PCI"),
    ]
    f = FakeFetcher(
        {
            TRUST: fp(TRUST, RICH, links),
            "https://www.vendor.example/legal/soc-reports": fp(
                "https://www.vendor.example/legal/soc-reports",
                "SOC 2",
                [("https://www.vendor.example/deeper/compliance", "More")],
            ),
            "https://www.vendor.example/security/iso-27001": fp(
                "https://www.vendor.example/security/iso-27001", "ISO 27001"
            ),
        }
    )
    discover(f)
    linked = f.requested[10:]
    assert linked == [
        "https://www.vendor.example/legal/soc-reports",
        "https://www.vendor.example/security/iso-27001",
    ]  # capped, blog skipped
    assert (
        "https://www.vendor.example/deeper/compliance" not in f.requested
    )  # one hop only


def test_pages_redirected_off_the_domain_are_dropped(env):
    login = "https://login.identity.example/authorize?client=1"
    f = FakeFetcher(
        {
            TRUST: fp(
                TRUST, RICH, [("https://www.vendor.example/compliance-docs", "x")]
            ),
            "https://www.vendor.example/compliance-docs": fp(
                login, "ISO 27001 sign in"
            ),
        }
    )
    discover(f)
    assert env.judged[1] == [TRUST]


def test_too_few_certifications_on_trust_pages_add_a_search(env):
    env.results = {
        "site:vendor.example SOC 2 ISO 27001 compliance certifications": [
            "https://www.vendor.example/legal/security-addendum.pdf",
            "https://www.vendor.example/blog/soc2-explained",  # editorial: skipped
            "https://elsewhere.example/vendor-review",  # off the domain
            TRUST,  # already fetched
        ],
        "Vendor Inc trust center SOC 2 ISO 27001 certifications": [
            "https://docs.vendor.example/compliance",
            "https://www.vendor.example/legal/security-addendum.pdf",  # duplicate
        ],
    }
    pdf = "https://www.vendor.example/legal/security-addendum.pdf"
    docs = "https://docs.vendor.example/compliance"
    f = FakeFetcher(
        {
            TRUST: fp(TRUST, "We take security seriously. SOC 2."),
            pdf: fp(pdf, "SOC 2 Type II report"),
            docs: fp(docs, "ISO 27001"),
        }
    )
    discover(f)
    assert env.searches == list(env.results)
    assert f.requested[10:] == [pdf, docs]
    assert env.judged[1] == [TRUST, pdf, docs]


def test_search_results_are_capped(env, monkeypatch):
    monkeypatch.setattr(web, "MAX_SEARCH_PAGES", 2)
    env.results = {
        "site:vendor.example SOC 2 ISO 27001 compliance certifications": [
            f"https://vendor.example/legal/{i}" for i in range(5)
        ]
    }
    f = FakeFetcher({})
    discover(f)
    assert f.requested[10:] == [
        "https://vendor.example/legal/0",
        "https://vendor.example/legal/1",
    ]


def test_without_a_domain_search_keeps_hosts_carrying_the_vendors_name(env):
    env.domain = None
    env.results = {
        "JumpCloud Inc trust center SOC 2 ISO 27001 certifications": [
            "https://jumpcloud.com/security",
            "https://jump-cloud.io/trust",
            "https://www.g2.com/products/jumpcloud/reviews",
            "https://jumpcloud.com/blog/what-is-soc-2",
        ]
    }
    f = FakeFetcher(
        {
            "https://jumpcloud.com/security": fp(
                "https://jumpcloud.com/security", "SOC 2"
            )
        }
    )
    discover(f, name="JumpCloud Inc")
    assert env.searches == ["JumpCloud Inc trust center SOC 2 ISO 27001 certifications"]
    assert f.requested == [
        "https://jumpcloud.com/security",
        "https://jump-cloud.io/trust",
    ]
    assert env.judged[1] == ["https://jumpcloud.com/security"]


def test_nothing_fetched_is_reported_without_a_model_call(env):
    env.domain = None
    result = discover(FakeFetcher({}))
    assert result["certifications_found"] == [] and env.judged is None
    assert result["uncertain"] == ["No vendor pages could be fetched"]


@pytest.mark.parametrize(
    "url, editorial",
    [
        ("https://okta.com/identity-101/soc-2/", True),
        ("https://jumpcloud.com/blog/what-is-soc-2-compliance", True),
        ("https://vendor.example/what-is-iso-27001", True),
        ("https://vendor.example/resources/whitepaper.pdf", True),
        ("https://vendor.example/careers/compliance-engineer", True),
        ("https://vendor.example/legal/compliance", False),
        ("https://vendor.example/press/vendor-achieves-iso-27001", False),
        ("https://vendor.example/security", False),
        (
            "https://blog.vendor.example/trust",
            False,
        ),  # host, not path: left to the judge
    ],
)
def test_is_editorial(url, editorial):
    assert web.is_editorial(url) is editorial


# ── Finding the vendor's domain ──────────────────────────────────────────────


def fake_yf(info):
    return SimpleNamespace(Ticker=lambda symbol: SimpleNamespace(info=info))


NO_DOMAIN = dataclasses.replace(vendors.OKTA, domain=None)


def test_the_directorys_domain_is_used_without_asking_yahoo(monkeypatch):
    def must_not_run(symbol):
        raise AssertionError("Yahoo was asked")

    monkeypatch.setattr(web, "yf", SimpleNamespace(Ticker=must_not_run))
    assert (
        web.company_domain(vendors.TCS) == "tcs.com"
    )  # once rejected: no name word in "tcs"


@pytest.mark.parametrize(
    "info, expected",
    [
        ({"longName": "Okta, Inc.", "website": "https://www.okta.com"}, "okta.com"),
        ({"longName": "Okta, Inc.", "website": "https://okta.com/"}, "okta.com"),
        # Yahoo's name for the symbol is not the vendor's: the ticker is out of date
        ({"longName": "Unrelated Holdings", "website": "https://www.okta.com"}, None),
        ({"longName": "Okta, Inc."}, None),
        ({"website": "https://www.okta.com"}, None),
    ],
)
def test_a_listed_vendor_without_a_domain_gets_its_symbols_website(
    monkeypatch, info, expected
):
    asked = []
    monkeypatch.setattr(
        web,
        "yf",
        SimpleNamespace(
            Ticker=lambda symbol: asked.append(symbol) or SimpleNamespace(info=info)
        ),
    )
    assert web.company_domain(NO_DOMAIN) == expected
    assert asked == ["OKTA"]  # its own symbol, not a search


def test_an_unlisted_vendor_without_a_website_has_no_domain(monkeypatch):
    def must_not_run(symbol):
        raise AssertionError("Yahoo was asked")

    monkeypatch.setattr(web, "yf", SimpleNamespace(Ticker=must_not_run))
    assert web.company_domain(vendors.PRIVATE) is None
    assert web.company_domain(
        dataclasses.replace(vendors.PRIVATE, domain="private.example")
    ) == ("private.example")


def test_company_domain_lookup_errors_mean_no_domain(monkeypatch):
    def boom(symbol):
        raise RuntimeError("yahoo down")

    monkeypatch.setattr(web, "yf", SimpleNamespace(Ticker=boom))
    assert web.company_domain(NO_DOMAIN) is None


# ── Search: SearXNG first, DDGS as the fallback ──────────────────────────────


@pytest.fixture
def searx(monkeypatch):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "results": [
                    {"url": "https://okta.com/trust"},
                    {"title": "no url"},
                    {"url": "https://x.example/"},
                ]
            },
        )

    monkeypatch.setattr(settings, "searxng_url", "http://searxng:8080/")
    monkeypatch.setattr(search_module, "_transport", httpx.MockTransport(handler))
    monkeypatch.setattr(
        search_module, "_ddgs", lambda q: pytest.fail("DDGS should not run")
    )
    return calls


def test_searxng_json_api(searx):
    assert asyncio.run(search_module.search("okta soc 2")) == [
        "https://okta.com/trust",
        "https://x.example/",
    ]
    [request] = searx
    assert str(request.url) == "http://searxng:8080/search?q=okta+soc+2&format=json"


@pytest.mark.parametrize(
    "failure",
    [
        lambda r: httpx.Response(503),
        lambda r: httpx.Response(200, content=b"<html>not json</html>"),
        lambda r: (_ for _ in ()).throw(httpx.ConnectError("refused", request=r)),
    ],
)
def test_searxng_failure_falls_back_to_ddgs(monkeypatch, failure):
    monkeypatch.setattr(settings, "searxng_url", "http://searxng:8080")
    monkeypatch.setattr(search_module, "_transport", httpx.MockTransport(failure))
    monkeypatch.setattr(search_module, "_ddgs", lambda q: ["https://ddg.example/"])
    assert asyncio.run(search_module.search("q")) == ["https://ddg.example/"]


def test_without_searxng_ddgs_is_used(monkeypatch):
    monkeypatch.setattr(settings, "searxng_url", None)
    monkeypatch.setattr(search_module, "_ddgs", lambda q: [f"https://ddg.example/?{q}"])
    assert asyncio.run(search_module.search("q")) == ["https://ddg.example/?q"]


def test_every_engine_failing_is_not_an_empty_answer(monkeypatch):
    monkeypatch.setattr(settings, "searxng_url", None)

    def boom(q):
        raise RuntimeError("ddgs blocked")

    monkeypatch.setattr(search_module, "_ddgs", boom)
    with pytest.raises(search_module.SearchUnavailable, match="RuntimeError"):
        asyncio.run(search_module.search("q"))


def searx_answers(monkeypatch, body, ddgs):
    monkeypatch.setattr(settings, "searxng_url", "http://searxng:8080")
    monkeypatch.setattr(
        search_module,
        "_transport",
        httpx.MockTransport(lambda r: httpx.Response(200, json=body)),
    )
    monkeypatch.setattr(search_module, "_ddgs", ddgs)
    return asyncio.run(search_module.search("q"))


BLOCKED = [["duckduckgo", "CAPTCHA"], ["google cse", "too many requests"]]


def test_searxng_with_every_engine_blocked_falls_back_to_ddgs(monkeypatch):
    # What SearXNG answers when its engines are rate-limited: 200, no results
    body = {"results": [], "unresponsive_engines": BLOCKED}
    got = searx_answers(monkeypatch, body, lambda q: ["https://ddg.example/"])
    assert got == ["https://ddg.example/"]


def test_searxng_blocked_and_ddgs_failing_is_unavailable(monkeypatch):
    def boom(q):
        raise RuntimeError("ratelimit")

    body = {"results": [], "unresponsive_engines": BLOCKED}
    with pytest.raises(search_module.SearchUnavailable):
        searx_answers(monkeypatch, body, boom)


def test_searxng_finding_nothing_is_an_answer(monkeypatch):
    def no_ddgs(q):
        pytest.fail("DDGS should not run")

    assert searx_answers(monkeypatch, {"results": []}, no_ddgs) == []
    # Some engines blocked, but another answered: its results stand
    body = {"results": [{"url": "https://a.example/"}], "unresponsive_engines": BLOCKED}
    assert searx_answers(monkeypatch, body, no_ddgs) == ["https://a.example/"]


def test_a_search_no_engine_answered_marks_the_result_unavailable(env, monkeypatch):
    async def down(query):
        env.searches.append(query)
        raise search_module.SearchUnavailable("SearXNG engines did not answer")

    monkeypatch.setattr(web, "search", down)
    env.verdicts = [["SOC2_Type2"]]
    result = discover(FakeFetcher({TRUST: fp(TRUST, "We hold SOC 2 Type II.")}))
    assert len(env.searches) == 2  # every query was tried
    assert result["certifications_found"] == ["SOC2_Type2"]  # the trust page stands
    assert result["search_unavailable"] is True


def test_a_search_that_answered_leaves_the_result_complete(env):
    env.verdicts = [["SOC2_Type2"]]
    result = discover(FakeFetcher({TRUST: fp(TRUST, "We hold SOC 2 Type II.")}))
    assert env.searches and "search_unavailable" not in result


def test_ddgs_keeps_only_http_links(monkeypatch):
    class FakeDDGS:
        def text(self, query, max_results):
            return [{"href": "https://a.example/"}, {"href": "javascript:x"}, {}]

    monkeypatch.setattr(search_module, "DDGS", FakeDDGS)
    assert search_module._ddgs("q") == ["https://a.example/"]


def test_a_menu_that_names_certifications_but_proves_few_adds_a_search(env):
    # IBM's compliance page lists programs by name only: the judge keeps none
    search = "site:vendor.example SOC 2 ISO 27001 compliance certifications"
    found = "https://www.vendor.example/news/iso-27001-certified"
    env.results = {search: [found]}
    env.verdicts = [["SOC2_Type2"], ["ISO27001", "SOC2_Type2"]]
    f = FakeFetcher(
        {TRUST: fp(TRUST, RICH), found: fp(found, "We are ISO 27001 certified")}
    )
    result = discover(f)
    # The search pages alone are judged a second time; nothing is judged twice
    assert env.judgements == [[TRUST], [found]]
    assert result["certifications_found"] == ["SOC2_Type2", "ISO27001"]
    assert result["evidence"] == ["SOC2_Type2 — quote", "ISO27001 — quote"]
    assert result["sources_checked"] == [TRUST, found]


def test_a_menu_with_no_search_results_keeps_what_the_judge_verified(env):
    env.verdicts = [["SOC2_Type2"]]
    f = FakeFetcher({TRUST: fp(TRUST, RICH)})
    assert discover(f)["certifications_found"] == ["SOC2_Type2"]
    assert len(env.judgements) == 1


def test_only_the_vendors_own_trust_pages_may_carry_badges(env):
    # A badge wall on compliance.vendor.example lists what the vendor holds;
    # a services page listing the same names may list what it sells
    services = "https://www.vendor.example/services/security"
    trust_path = "https://www.vendor.example/trust"
    f = FakeFetcher(
        {
            TRUST: fp(TRUST, RICH, [(services, "Compliance services")]),
            trust_path: fp(trust_path, RICH),
            services: fp(services, RICH),
        }
    )
    env.verdicts = [THREE]
    discover(f)
    assert env.badge_pages == [frozenset({TRUST, trust_path})]


@pytest.mark.parametrize(
    "url, trust",
    [
        ("https://compliance.vendor.example/", True),
        ("https://trust.vendor.example/documents", True),
        ("https://www.vendor.example/trust/", True),
        ("https://vendor.example/security/compliance", True),
        ("https://www.vendor.example/services/security", False),
        ("https://www.vendor.example/en-us/trust/compliance.html", False),
        ("https://trust.other.example/", False),
        ("https://other.example/trust", False),  # a trust path on someone else's site
        ("https://blog.vendor.example/compliance", False),
        ("https://compliance.vendor.example.evil.example/", False),
    ],
)
def test_is_trust_page(url, trust):
    assert fetch.is_trust_page(url, "vendor.example") is trust


def test_merge_results_keeps_each_certifications_first_evidence():
    first = {
        "certifications_found": ["A"],
        "evidence": ["A — 1"],
        "sources_checked": ["u1"],
        "regulatory_frameworks_disclosed": ["SOX"],
    }
    second = {
        "certifications_found": ["A", "B"],
        "evidence": ["A — 2", "B — 2"],
        "sources_checked": ["u1", "u2"],
        "regulatory_frameworks_disclosed": ["GDPR"],
        "uncertain": ["x"],
    }
    merged = web.merge_results(first, second)
    assert merged["certifications_found"] == ["A", "B"]
    assert merged["evidence"] == ["A — 1", "B — 2"]
    assert merged["sources_checked"] == ["u1", "u2"]
    assert merged["regulatory_frameworks_disclosed"] == ["GDPR", "SOX"]
    assert merged["uncertain"] == ["x"] and merged["explicitly_not_mentioned"] == []


def test_merge_results_keeps_both_judgements_injection_checks():
    """A search-page judgement must not erase a flag on the vendor's own page (ADR 0046)."""
    page = {"source": "vendor page", "where": "u1", "score": 0.99, "excerpt": "x"}
    first = {
        "certifications_found": [],
        "injection": {"status": "checked", "findings": [page]},
    }
    second = {
        "certifications_found": [],
        "injection": {"status": "checked", "findings": []},
    }
    assert web.merge_results(first, second)["injection"] == {
        "status": "checked",
        "findings": [page],
    }
    assert "injection" not in web.merge_results({}, {})
