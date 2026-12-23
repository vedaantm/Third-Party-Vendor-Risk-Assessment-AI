# backend/app/services/certs/web.py

"""
Certifications from the vendor's own web pages (ADR 0020), in order:

  1. The vendor's domain, from its listed website, checked against its
     name (so "Vanta" never resolves to an unrelated site).
  2. Its trust and security pages, tried directly: trust.<domain>,
     <domain>/security, /trust, /compliance, ...
  3. One hop of links on those pages that look like compliance pages.
  4. Only if none of that names a certification: web search (SearXNG),
     keeping results on the vendor's domain — or, with no known domain,
     results whose host carries the vendor's name.
  5. The pattern scan and the judge (judge.judge_pages) over what was
     fetched.

Returns the shape compliance_discovery expects.
"""

import asyncio
import re
import urllib.parse

import yfinance as yf

from app.log import get_logger
from app.services.certs.fetch import (
    FetchedPage,
    Fetcher,
    compliance_links,
    host_of,
    on_domain,
    trust_page_urls,
)
from app.services.certs.judge import empty_result, judge_pages
from app.services.certs.patterns import certs_named
from app.services.certs.search import search
from app.services.name_matching import core_tokens
from app.services.scraper import _find_ticker

log = get_logger(__name__)

MAX_LINKED_PAGES = 6
# Search as well unless the vendor's own pages already name this many
# distinct certifications: one stray mention is not a certification list
ENOUGH_CERTS = 3
# Articles about standards ("What is SOC 2?") name certifications without
# claiming them; a vendor's claim lives on its trust, security, legal or
# press pages. Search results and links under these paths are skipped.
EDITORIAL = re.compile(
    r"/(?:blogs?|identity-101|learn(?:ing)?|glossary|resources|webinars?|events?|"
    r"careers|jobs|podcasts?|academy|guides?|customers?|what-is[^/]*)(?:/|$)",
    re.IGNORECASE,
)
MAX_SEARCH_PAGES = 6

DOMAIN_STOPWORDS = {
    "tech",
    "corp",
    "group",
    "company",
    "services",
    "solutions",
    "the",
    "inc",
    "ltd",
}


def company_domain(company_name: str) -> str | None:
    """
    The vendor's domain from its listed website, if that listing is really
    this vendor: the listed name must share a word with ours, and the
    domain must contain one of our name's longer words.
    """
    try:
        ticker_symbol = _find_ticker(company_name)
        if not ticker_symbol:
            return None
        info = yf.Ticker(ticker_symbol).info

        long_name = info.get("longName", "") or info.get("shortName", "")
        if long_name:
            name_tokens = (
                set(re.findall(r"[a-z]+", company_name.lower())) - DOMAIN_STOPWORDS
            )
            long_tokens = (
                set(re.findall(r"[a-z]+", long_name.lower())) - DOMAIN_STOPWORDS
            )
            if not (name_tokens & long_tokens):
                log.info(
                    "cert_web.domain_rejected",
                    vendor=company_name,
                    reason="name_mismatch",
                    listed_name=long_name,
                )
                return None

        website = info.get("website")
        if not website:
            return None
        domain = host_of(website)
        meaningful = {
            t
            for t in re.findall(r"[a-z]{4,}", company_name.lower())
            if t not in DOMAIN_STOPWORDS
        }
        if meaningful and not any(t in domain.split(".")[0] for t in meaningful):
            log.info(
                "cert_web.domain_rejected",
                vendor=company_name,
                reason="domain_mismatch",
                domain=domain,
            )
            return None
        return domain or None
    except Exception as e:  # noqa: BLE001 - yfinance raises many types; no domain is normal
        log.warning("cert_web.domain_lookup_failed", vendor=company_name, error=str(e))
        return None


def is_editorial(url: str) -> bool:
    return bool(EDITORIAL.search(urllib.parse.urlsplit(url).path))


def _certs_named(pages: list[FetchedPage]) -> set[str]:
    return set().union(*(certs_named(p.text) for p in pages))


def _search_filter(company_name: str, domain: str | None):
    if domain:
        return lambda url: on_domain(url, domain)
    tokens = [t for t in core_tokens(company_name) if len(t) >= 3]
    token = tokens[0] if tokens else company_name.lower().split()[0]
    return lambda url: token in host_of(url).replace("-", "")


async def _search_pages(
    fetcher: Fetcher, company_name: str, domain: str | None
) -> list[FetchedPage]:
    queries = [f"{company_name} trust center SOC 2 ISO 27001 certifications"]
    if domain:
        queries.insert(0, f"site:{domain} SOC 2 ISO 27001 compliance certifications")
    keep = _search_filter(company_name, domain)
    urls: list[str] = []
    for query in queries:
        urls += [
            u
            for u in await search(query)
            if keep(u)
            and not is_editorial(u)
            and u not in urls
            and u not in fetcher.visited
        ]
    log.info("cert_web.search_candidates", vendor=company_name, pages=len(urls))
    return await fetcher.fetch_many(urls[:MAX_SEARCH_PAGES])


async def discover_via_web(company_name: str, fetcher: Fetcher | None = None) -> dict:
    domain = await asyncio.to_thread(company_domain, company_name)
    log.info("cert_web.domain", vendor=company_name, domain=domain)
    async with fetcher or Fetcher() as f:
        pages: list[FetchedPage] = []
        if domain:
            pages = await f.fetch_many(trust_page_urls(domain))
            linked = [u for p in pages for u in compliance_links(p, domain)]
            fetched = {p.url for p in pages}
            linked = [
                u
                for u in dict.fromkeys(linked)
                if u not in fetched and not is_editorial(u)
            ]
            pages += await f.fetch_many(linked[:MAX_LINKED_PAGES])
            # Redirected off the vendor's domain (e.g. to a sign-in page)
            pages = [p for p in pages if on_domain(p.url, domain)]
            log.info(
                "cert_web.trust_pages",
                vendor=company_name,
                pages=len(pages),
                urls=[p.url for p in pages],
            )
        if len(_certs_named(pages)) < ENOUGH_CERTS:
            pages += await _search_pages(f, company_name, domain)
        if not pages:
            return empty_result([], ["No vendor pages could be fetched"])
        return await judge_pages(company_name, [p.page() for p in pages])
