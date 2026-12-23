"""
Certification discovery from the vendor's own pages
(app/services/certs/web.py and search.py, ADR 0020): trust pages first,
one hop of compliance links, search only when those name too little,
then the judge. Fetching, search and the judge are faked.
"""

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from app.services.certs import search as search_module
from app.services.certs import web
from app.services.certs.fetch import FetchedPage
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
        domain="vendor.example", searches=[], results={}, judged=None
    )

    monkeypatch.setattr(web, "company_domain", lambda name: state.domain)

    async def search(query):
        state.searches.append(query)
        return state.results.get(query, [])

    monkeypatch.setattr(web, "search", search)

    async def judge_pages(vendor, pages):
        state.judged = (vendor, [p.url for p in pages])
        return {
            "certifications_found": ["judged"],
            "sources_checked": [p.url for p in pages],
        }

    monkeypatch.setattr(web, "judge_pages", judge_pages)
    return state


def discover(fetcher, name="Vendor Inc"):
    return asyncio.run(web.discover_via_web(name, fetcher=fetcher))


TRUST = "https://trust.vendor.example/"
RICH = "Certifications: SOC 2 Type II, ISO 27001, PCI DSS Level 1 and ISO 27701."


def test_trust_pages_that_list_certifications_need_no_search(env):
    f = FakeFetcher({TRUST: fp(TRUST, RICH)})
    assert discover(f)["certifications_found"] == ["judged"]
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


@pytest.mark.parametrize(
    "info, expected",
    [
        ({"longName": "Okta, Inc.", "website": "https://www.okta.com"}, "okta.com"),
        ({"longName": "Okta, Inc.", "website": "https://okta.com/"}, "okta.com"),
        ({"longName": "Unrelated Holdings", "website": "https://www.okta.com"}, None),
        ({"longName": "Okta, Inc.", "website": "https://ovbhd.com"}, None),
        ({"longName": "Okta, Inc."}, None),
    ],
)
def test_company_domain(monkeypatch, info, expected):
    monkeypatch.setattr(web, "_find_ticker", lambda name: "OKTA")
    monkeypatch.setattr(web, "yf", fake_yf(info))
    assert web.company_domain("Okta") == expected


def test_company_domain_none_without_a_listing(monkeypatch):
    monkeypatch.setattr(web, "_find_ticker", lambda name: "")
    assert web.company_domain("Private Startup") is None


def test_company_domain_lookup_errors_mean_no_domain(monkeypatch):
    def boom(name):
        raise RuntimeError("yahoo down")

    monkeypatch.setattr(web, "_find_ticker", boom)
    assert web.company_domain("Okta") is None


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


def test_every_engine_failing_gives_no_results(monkeypatch):
    monkeypatch.setattr(settings, "searxng_url", None)

    def boom(q):
        raise RuntimeError("ddgs blocked")

    monkeypatch.setattr(search_module, "_ddgs", boom)
    assert asyncio.run(search_module.search("q")) == []


def test_ddgs_keeps_only_http_links(monkeypatch):
    class FakeDDGS:
        def text(self, query, max_results):
            return [{"href": "https://a.example/"}, {"href": "javascript:x"}, {}]

    monkeypatch.setattr(search_module, "DDGS", FakeDDGS)
    assert search_module._ddgs("q") == ["https://a.example/"]
