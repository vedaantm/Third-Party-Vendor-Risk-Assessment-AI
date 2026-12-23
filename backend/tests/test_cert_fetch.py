"""
Fetching vendor pages (app/services/certs/fetch.py, ADR 0020): only public
http(s) hosts, every redirect hop checked, robots.txt honoured, sizes
capped; HTML and PDF turned into text and links.
"""

import asyncio
import re

import httpx
import pytest

from app.services.certs import fetch
from app.services.certs.fetch import (
    MAX_BYTES,
    BlockedURL,
    FetchedPage,
    Fetcher,
    check_public,
    compliance_links,
    html_to_text,
    on_domain,
    trust_page_urls,
    url_key,
)

PUBLIC = "93.184.215.14"
ADDRESSES = {
    "vendor.example": [PUBLIC],
    "trust.vendor.example": [PUBLIC],
    "cdn.example": [PUBLIC],
    "intranet.vendor.example": ["10.0.0.5"],
    "metadata.example": ["169.254.169.254"],
    "mixed.example": [PUBLIC, "127.0.0.1"],
    "v6.example": ["2606:4700::1111"],
    "v6local.example": ["::1"],
}


@pytest.fixture(autouse=True)
def dns(monkeypatch):
    async def resolve(host):
        return ADDRESSES.get(host, [])

    monkeypatch.setattr(fetch, "resolve", resolve)


def run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize(
    "url",
    [
        "https://vendor.example/trust",
        "http://vendor.example/",
        "https://v6.example/",
        "https://vendor.example:443/x",
    ],
)
def test_public_urls_pass(url):
    run(check_public(url))


@pytest.mark.parametrize(
    "url, reason",
    [
        ("ftp://vendor.example/file", "not an http(s) URL"),
        ("file:///etc/passwd", "not an http(s) URL"),
        ("https://vendor.example:8080/", "non-default port"),
        ("https://intranet.vendor.example/", "non-public address"),
        ("http://metadata.example/latest/meta-data/", "non-public address"),
        (
            "https://mixed.example/",
            "non-public address",
        ),  # any private address blocks it
        ("https://v6local.example/", "non-public address"),
        ("https://nowhere.example/", "does not resolve"),
    ],
)
def test_unsafe_urls_are_blocked(url, reason):
    with pytest.raises(BlockedURL, match=re.escape(reason)):
        run(check_public(url))


def test_literal_private_ip_is_blocked(monkeypatch):
    async def resolve(host):
        return [host]

    monkeypatch.setattr(fetch, "resolve", resolve)
    with pytest.raises(BlockedURL):
        run(check_public("http://127.0.0.1/admin"))


# ── Fetcher over a fake network ──────────────────────────────────────────────

HTML = "text/html; charset=utf-8"


def fetcher(routes, seen=None):
    """routes: URL -> httpx.Response (or a callable returning one)."""

    def handler(request):
        url = str(request.url)
        if seen is not None:
            seen.append(url)
        route = routes.get(url)
        if route is None:
            return httpx.Response(404)
        return route(request) if callable(route) else route

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=False
    )
    return Fetcher(client)


def page(html, status=200, content_type=HTML, **headers):
    return httpx.Response(
        status,
        headers={"content-type": content_type, **headers},
        content=html.encode() if isinstance(html, str) else html,
    )


def redirect(to):
    return httpx.Response(302, headers={"location": to})


def fetch_one(routes, url, seen=None):
    async def go():
        async with fetcher(routes, seen) as f:
            return await f.fetch(url), f.visited

    return run(go())


def test_html_page_becomes_text_and_links():
    got, visited = fetch_one(
        {
            "https://vendor.example/trust": page(
                '<p>We are <b>SOC 2</b> certified.</p><a href="/legal/compliance">Compliance</a>'
                '<a href="mailto:x@vendor.example">mail</a>'
            )
        },
        "https://vendor.example/trust",
    )
    assert got.text == "We are SOC 2 certified. Compliance mail"
    assert got.links == [("https://vendor.example/legal/compliance", "Compliance")]
    assert visited == ["https://vendor.example/trust"]


def test_redirects_are_followed_and_the_final_url_kept():
    got, visited = fetch_one(
        {
            "https://vendor.example/trust": redirect("https://trust.vendor.example/"),
            "https://trust.vendor.example/": page("<p>ISO 27001</p>"),
        },
        "https://vendor.example/trust",
    )
    assert got.url == "https://trust.vendor.example/" and visited == [got.url]


def test_a_redirect_to_a_private_address_is_not_followed():
    seen = []
    got, _ = fetch_one(
        {
            "https://vendor.example/trust": redirect("http://metadata.example/latest/"),
            "http://metadata.example/latest/": page("secret"),
        },
        "https://vendor.example/trust",
        seen,
    )
    assert got is None and "http://metadata.example/latest/" not in seen


def test_redirect_loops_stop():
    got, _ = fetch_one(
        {"https://vendor.example/a": redirect("https://vendor.example/a")},
        "https://vendor.example/a",
    )
    assert got is None


def test_robots_txt_is_honoured():
    seen = []
    got, _ = fetch_one(
        {
            "https://vendor.example/robots.txt": page(
                "User-agent: *\nDisallow: /private/", content_type="text/plain"
            ),
            "https://vendor.example/private/trust": page("<p>SOC 2</p>"),
        },
        "https://vendor.example/private/trust",
        seen,
    )
    assert got is None and seen == ["https://vendor.example/robots.txt"]


def test_robots_txt_is_read_once_per_site():
    seen = []

    async def go():
        async with fetcher(
            {
                "https://vendor.example/a": page("<p>a</p>"),
                "https://vendor.example/b": page("<p>b</p>"),
            },
            seen,
        ) as f:
            await f.fetch_many(["https://vendor.example/a", "https://vendor.example/b"])

    run(go())
    assert seen.count("https://vendor.example/robots.txt") == 1


@pytest.mark.parametrize(
    "response",
    [
        page("<p>x</p>", status=500),
        page("<p>x</p>", status=403),
        page(b"\x89PNG", content_type="image/png"),
        page("", content_type=HTML),  # no text
        page("%PDF-1.4 broken", content_type="application/pdf"),  # unparseable PDF
        page(
            "<p>x</p>", **{"content-length": str(MAX_BYTES + 1)}
        ),  # declared too large
    ],
)
def test_unusable_responses_give_no_page(response):
    got, visited = fetch_one(
        {"https://vendor.example/x": response}, "https://vendor.example/x"
    )
    assert got is None and visited == []


def test_a_body_larger_than_the_cap_is_cut_off_unread(monkeypatch):
    """No content-length (a streamed body): reading stops at the cap."""
    monkeypatch.setattr(fetch, "MAX_BYTES", 1000)
    sent = []

    async def chunks():
        for _ in range(50):
            sent.append(1)
            yield b"<p>" + b"x" * 200 + b"</p>"

    streamed = httpx.Response(200, headers={"content-type": HTML}, content=chunks())
    assert "content-length" not in streamed.headers
    got, _ = fetch_one(
        {"https://vendor.example/big": streamed}, "https://vendor.example/big"
    )
    assert got is None
    assert len(sent) < 50  # stopped early, not read to the end


def test_network_errors_give_no_page():
    def boom(request):
        raise httpx.ConnectTimeout("slow", request=request)

    got, _ = fetch_one({"https://vendor.example/x": boom}, "https://vendor.example/x")
    assert got is None


def test_fetch_many_drops_duplicates_and_failures():
    seen = []

    async def go():
        async with fetcher(
            {
                "https://vendor.example/trust": redirect(
                    "https://trust.vendor.example/"
                ),
                "https://trust.vendor.example/": page("<p>t</p>"),
                "https://vendor.example/security": page("<p>s</p>"),
            },
            seen,
        ) as f:
            pages = await f.fetch_many(
                [
                    "https://vendor.example/trust",
                    "https://trust.vendor.example",
                    "https://vendor.example/security",
                    "https://vendor.example/security/",
                    "https://vendor.example/missing",
                ]
            )
            return [p.url for p in pages], f.visited

    urls, visited = run(go())
    assert urls == ["https://trust.vendor.example/", "https://vendor.example/security"]
    assert visited == urls
    assert (
        seen.count("https://vendor.example/security")
        + seen.count("https://vendor.example/security/")
        == 1
    )


# ── Parsing and helpers ──────────────────────────────────────────────────────


def test_html_to_text_keeps_badge_alt_text_and_drops_code():
    text, _ = html_to_text(
        '<script>var c="SOC 3"</script><style>.x{}</style>'
        '<img alt="ISO 27001 badge"><img src="x.png"><noscript>SOC 1</noscript>'
        "<footer>PCI DSS</footer>",
        "https://vendor.example/",
    )
    assert text == "ISO 27001 badge PCI DSS"


def test_trust_page_urls():
    urls = trust_page_urls("vendor.example")
    assert urls[:3] == [
        "https://trust.vendor.example/",
        "https://security.vendor.example/",
        "https://compliance.vendor.example/",
    ]
    assert "https://www.vendor.example/security" in urls and len(urls) == 10


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://vendor.example/a", True),
        ("https://www.vendor.example/a", True),
        ("https://trust.vendor.example/", True),
        ("https://vendor.example.evil.com/", False),
        ("https://notvendor.example/", False),
    ],
)
def test_on_domain(url, expected):
    assert on_domain(url, "vendor.example") is expected


def test_compliance_links_stay_on_the_domain_and_look_relevant():
    p = FetchedPage(
        "https://vendor.example/trust",
        "",
        [
            ("https://vendor.example/legal/compliance", "Compliance"),
            ("https://vendor.example/docs#soc2", "Our SOC 2 report"),
            ("https://vendor.example/security/iso-27001", "Learn more"),
            ("https://vendor.example/pricing", "Pricing"),
            ("https://other.example/compliance", "Compliance"),
            ("https://vendor.example/legal/compliance#top", "Compliance again"),
        ],
    )
    assert compliance_links(p, "vendor.example") == [
        "https://vendor.example/legal/compliance",
        "https://vendor.example/docs",
        "https://vendor.example/security/iso-27001",
    ]


def test_url_key():
    assert (
        url_key("https://v.example/trust/#x")
        == url_key("https://v.example/trust")
        == "https://v.example/trust"
    )
