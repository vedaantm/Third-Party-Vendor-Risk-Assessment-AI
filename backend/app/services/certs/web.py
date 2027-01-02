# backend/app/services/certs/web.py

"""
Certifications from the vendor's own web pages (ADR 0020), in order:

  1. The vendor's domain, from the company the user picked (ADR 0024):
     the directory's website, else the one Yahoo lists for its confirmed
     symbol, else the website the user gave. Never found by name.
  2. Its trust and security pages, tried directly: trust.<domain>,
     <domain>/security, /trust, /compliance, ...
  3. One hop of links on those pages that look like compliance pages.
  4. Only if those pages name fewer than three certifications, or name
     them without proving them (a menu): web search (SearXNG),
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

from app.guardrails import prompt_guard
from app.log import get_logger
from app.services.certs.fetch import (
    FetchedPage,
    Fetcher,
    compliance_links,
    host_of,
    is_trust_page,
    on_domain,
    trust_page_urls,
)
from app.services.certs.judge import empty_result, judge_pages
from app.services.certs.patterns import certs_named
from app.services.certs.search import SearchUnavailable, search
from app.services.companies.directory import host
from app.services.companies.identity import VendorIdentity
from app.services.deadline import call_with_deadline
from app.services.name_matching import core_tokens
from app.services.scraper import yahoo_names_agree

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


def company_domain(vendor: VendorIdentity) -> str | None:
    """
    The vendor's own domain. The directory's website is the company's own
    (Wikidata's official website, or the one the user gave); a listed
    company without one gets the website Yahoo lists for its symbol, once
    Yahoo's name for the symbol is confirmed to be the vendor's.
    """
    if vendor.domain:
        return vendor.domain
    if not vendor.yahoo_symbol:
        return None
    try:
        info = call_with_deadline(lambda: yf.Ticker(vendor.yahoo_symbol).info)
    except Exception as e:  # noqa: BLE001 - yfinance raises many types; no domain is normal
        log.warning("cert_web.domain_lookup_failed", vendor=vendor.name, error=str(e))
        return None
    listed_name = info.get("longName") or info.get("shortName") or ""
    if not listed_name or not yahoo_names_agree(vendor, listed_name):
        log.warning(
            "cert_web.domain_rejected",
            vendor=vendor.name,
            symbol=vendor.yahoo_symbol,
            listed_name=listed_name,
        )
        return None
    return host(info.get("website") or "")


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
    fetcher: Fetcher, company_name: str, domain: str | None, down: list[str]
) -> list[FetchedPage]:
    """The pages search finds; a query no engine could answer goes in down."""
    queries = [f"{company_name} trust center SOC 2 ISO 27001 certifications"]
    if domain:
        queries.insert(0, f"site:{domain} SOC 2 ISO 27001 compliance certifications")
    keep = _search_filter(company_name, domain)
    urls: list[str] = []
    for query in queries:
        try:
            found = await search(query)
        except SearchUnavailable as e:
            down.append(str(e))
            continue
        urls += [
            u
            for u in found
            if keep(u)
            and not is_editorial(u)
            and u not in urls
            and u not in fetcher.visited
        ]
    log.info("cert_web.search_candidates", vendor=company_name, pages=len(urls))
    return await fetcher.fetch_many(urls[:MAX_SEARCH_PAGES])


async def discover_via_web(
    vendor: VendorIdentity, fetcher: Fetcher | None = None
) -> dict:
    """
    What the vendor's pages prove. search_unavailable is set when a search
    was needed and no engine answered: the result may then miss what the
    search would have found, and must not pass for complete.
    """
    down: list[str] = []
    result = await _discover(vendor, fetcher, down)
    if down:
        log.warning("cert_web.search_unavailable", vendor=vendor.name, reason=down[0])
        result = {**result, "search_unavailable": True}
    return result


async def _discover(
    vendor: VendorIdentity, fetcher: Fetcher | None, down: list[str]
) -> dict:
    company_name = vendor.name
    domain = await asyncio.to_thread(company_domain, vendor)
    log.info("cert_web.domain", vendor=company_name, domain=domain)
    async with fetcher or Fetcher() as f:
        pages: list[FetchedPage] = []
        badges: frozenset[str] = frozenset()  # the vendor's own trust pages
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
            badges = frozenset(p.url for p in pages if is_trust_page(p.url, domain))
            log.info(
                "cert_web.trust_pages",
                vendor=company_name,
                pages=len(pages),
                urls=[p.url for p in pages],
            )
        if len(_certs_named(pages)) >= ENOUGH_CERTS:
            # Named is not shown: a menu ("SOC 1 SOC 2 ISO 27001 ...") names
            # many certifications and proves none. Judge the vendor's pages
            # first, and search as well when too few survive the judge.
            own = await judge_pages(
                company_name, [p.page() for p in pages], badge_pages=badges
            )
            if len(own["certifications_found"]) >= ENOUGH_CERTS:
                return own
            found = await _search_pages(f, company_name, domain, down)
            if not found:
                return own
            log.info(
                "cert_web.search_after_judge",
                vendor=company_name,
                verified=len(own["certifications_found"]),
                pages=len(found),
            )
            return merge_results(
                own, await judge_pages(company_name, [p.page() for p in found])
            )
        pages += await _search_pages(f, company_name, domain, down)
        if not pages:
            return empty_result([], ["No vendor pages could be fetched"])
        return await judge_pages(
            company_name, [p.page() for p in pages], badge_pages=badges
        )


def merge_results(first: dict, second: dict) -> dict:
    """Two judgements of different pages as one; a certification keeps its first evidence."""
    merged: dict = {key: list(first.get(key, [])) for key in empty_result([])}
    for cert, evidence in zip(
        second.get("certifications_found", []), second.get("evidence", []), strict=False
    ):
        if cert not in merged["certifications_found"]:
            merged["certifications_found"].append(cert)
            merged["evidence"].append(evidence)
    for key in (
        "regulatory_frameworks_disclosed",
        "uncertain",
        "explicitly_not_mentioned",
        "sources_checked",
    ):
        merged[key] += [v for v in second.get(key, []) if v not in merged[key]]
    merged["regulatory_frameworks_disclosed"].sort()
    injection = prompt_guard.merge(first.get("injection"), second.get("injection"))
    if injection:
        merged["injection"] = injection
    return merged
