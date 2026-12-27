# backend/app/services/csa_star_connector.py

"""
CSA STAR Registry connector (ADR 0028).

The Cloud Security Alliance's STAR Registry is public: anyone can search it
at cloudsecurityalliance.org/star/registry, no key or membership needed. It
replaces a hand-written list of 22 companies that claimed, among other
things, Level 2 for Workday (really Level 1) and listings for Infosys and
Wipro (not in the registry at all).

A lookup:
  1. Index: /star/registry/suggestions lists every organization with its
     services, as JSON (about 3,100 organizations). Fetched once a day.
  2. Match: the vendor's names must equal an organization's name (legal
     suffixes aside: "Workday" = "Workday Inc."), or failing that one of
     its service names ("IBM" = "IBM Cloud"'s service "IBM Corporation").
     Exactly one organization, or none: two matches is a guess.
  3. Listings: the search page gives that organization's page; its page
     lists every service with the STAR levels it was assessed at.
  4. Assessments: a service's page shows each assessment and whether the
     registry has marked it lapsed ("(Deprecated)", "(Expired)"). Level 2
     services are read first, at most MAX_SERVICE_PAGES pages in all.

Tiers, from the highest-level assessment that is current:
  Level 2 (STAR Certification, Attestation, C-STAR: third-party audits)
                                          → VERIFIED_REGISTRY
  Level 1 (CAIQ self-assessment)          → CORROBORATED
Anything else (not listed, only lapsed assessments, two candidate
organizations, a page that cannot be read) claims nothing. Every result
says why in "csa_star_status"; "unavailable" means the registry could not
be read, not that the vendor is absent from it.
"""

import json
import re
import time
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup, Tag

from app.log import get_logger
from app.services.companies.identity import VendorIdentity
from app.services.name_matching import core_tokens, names_exact

log = get_logger(__name__)

SITE = "https://cloudsecurityalliance.org"
REGISTRY = f"{SITE}/star/registry"
INDEX_URL = f"{REGISTRY}/suggestions"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; VendorIQ registry check)"}
TIMEOUT = httpx.Timeout(15.0, connect=5.0)

INDEX_TTL_SECONDS = 24 * 60 * 60
# The registry lists about 3,100 organizations: an index far smaller than
# that is a broken or changed endpoint, and would turn "unreadable" into
# "not listed" for every vendor.
MIN_INDEX_SIZE = 1000
MAX_SERVICE_PAGES = 8

LEVEL_2, LEVEL_1 = "star_level_2", "star_level_1"
TIER = {LEVEL_2: "VERIFIED_REGISTRY", LEVEL_1: "CORROBORATED"}
LEVEL_NAME = {LEVEL_2: "Level 2", LEVEL_1: "Level 1"}
RANK = {LEVEL_1: 1, LEVEL_2: 2}
# A marker the registry shows on an assessment that is still valid
CURRENT_MARKERS = {"expiring soon"}

_SLUG = re.compile(r"^/star/registry/[a-z0-9][a-z0-9-]*$")
_MARKER = re.compile(r"^\((.+)\)$")
_RENEWED = re.compile(r"\bon ([A-Z][a-z]+ \d{1,2}, \d{4})")

_index: list[tuple[str, tuple[str, ...]]] | None = None
_index_at = 0.0


class RegistryUnreadable(Exception):
    """A registry page could not be fetched or no longer has the expected shape."""


@dataclass(frozen=True)
class Assessment:
    level: str  # LEVEL_1 or LEVEL_2
    name: str  # "STAR Attestation v4.1"
    service: str
    renewed: str | None  # "December 02, 2026"
    current: bool
    url: str


def result(status: str, tier: str | None = None, evidence: str | None = None) -> dict:
    return {
        "csa_star_found": tier is not None,
        "csa_star_tier": tier,
        "csa_star_evidence": evidence,
        "csa_star_status": status,
    }


# ── Matching ──────────────────────────────────────────────────────────────


def lookup_names(vendor: VendorIdentity) -> list[str]:
    """
    The names a registry entry may be matched on. Aliases that are one short
    word ("TCS", "ITL", "SFDC") are left out: across 3,000 organizations an
    acronym names someone else too often. The vendor's own name always counts.
    """
    names = [vendor.name]
    for alias in vendor.names:
        tokens = core_tokens(alias)
        if len(tokens) >= 2 or len("".join(tokens)) >= 5:
            names.append(alias)
    return list(dict.fromkeys(names))


def match_organization(
    names: list[str], index: list[tuple[str, tuple[str, ...]]]
) -> tuple[str | None, str]:
    """(organization, how) where how is "name", "service", "none" or "ambiguous"."""

    def named(text: str) -> bool:
        return any(names_exact(n, text) for n in names)

    for how, hits in (
        ("name", {org for org, _ in index if named(org)}),
        ("service", {org for org, services in index if any(map(named, services))}),
    ):
        if len(hits) == 1:
            return hits.pop(), how
        if len(hits) > 1:
            log.info("csa_star.ambiguous", names=names, candidates=sorted(hits)[:5])
            return None, "ambiguous"
    return None, "none"


# ── Fetching and parsing ──────────────────────────────────────────────────


async def _get(client: httpx.AsyncClient, url: str, **params: str) -> httpx.Response:
    try:
        response = await client.get(url, params=params or None)
    except httpx.HTTPError as e:
        raise RegistryUnreadable(f"{url}: {type(e).__name__}") from e
    # A redirect may only stay on the registry's own site
    if urlsplit(str(response.url)).netloc != urlsplit(SITE).netloc:
        raise RegistryUnreadable(f"{url}: redirected off {SITE}")
    if response.status_code != 200:
        raise RegistryUnreadable(f"{url}: HTTP {response.status_code}")
    return response


def parse_index(payload: object) -> list[tuple[str, tuple[str, ...]]]:
    if not isinstance(payload, list):
        raise RegistryUnreadable("index: not a list")
    index = []
    for item in payload:
        if (
            isinstance(item, list)
            and len(item) == 2
            and isinstance(item[0], str)
            and isinstance(item[1], list)
        ):
            services = tuple(s.strip() for s in item[1] if isinstance(s, str))
            index.append((item[0].strip(), services))
    if len(index) < MIN_INDEX_SIZE:
        raise RegistryUnreadable(f"index: {len(index)} organizations")
    return index


async def load_index(client: httpx.AsyncClient) -> list[tuple[str, tuple[str, ...]]]:
    global _index, _index_at
    if _index is not None and time.monotonic() - _index_at < INDEX_TTL_SECONDS:
        return _index
    response = await _get(client, INDEX_URL)
    try:
        payload = response.json()
    except json.JSONDecodeError as e:
        raise RegistryUnreadable("index: not JSON") from e
    _index, _index_at = parse_index(payload), time.monotonic()
    log.info("csa_star.index_loaded", organizations=len(_index))
    return _index


def organization_path(html: str, organization: str) -> str:
    """The registry path of the search result titled `organization`."""
    soup = BeautifulSoup(html, "lxml")
    for card in soup.select(".c-registry-results__card"):
        title = card.select_one(".c-registry-results__card-title h3")
        link = card.select_one("a.csa-go[href]")
        if title and link and title.get_text(strip=True) == organization:
            href = str(link["href"])
            if _SLUG.match(href):
                return href
    raise RegistryUnreadable(f"search: no result titled {organization!r}")


def service_links(html: str, base: str) -> list[tuple[str, set[str]]]:
    """(service page URL, its program terms) for each service, Level 2 first."""
    soup = BeautifulSoup(html, "lxml")
    services = []
    for card in soup.select(".star-registry-card"):
        link = card.select_one(".c-registry-cta a[href]")
        if link is None:
            continue
        url = urljoin(base, str(link["href"]))
        if not url.startswith(f"{REGISTRY}/"):
            continue
        terms = set(str(card.get("data-filter-terms", "")).split())
        services.append((url, terms))
    if not services:
        raise RegistryUnreadable(f"{base}: no services")
    star = [s for s in services if s[1] & {LEVEL_1, LEVEL_2}]
    return sorted(star, key=lambda s: LEVEL_2 not in s[1])


def _marker(item: Tag) -> str | None:
    for span in item.find_all("span"):
        m = _MARKER.match(span.get_text(" ", strip=True))
        if m:
            return m.group(1).strip().lower()
    return None


def assessments(html: str, url: str) -> list[Assessment]:
    soup = BeautifulSoup(html, "lxml")
    heading = soup.select_one("h1")
    service = heading.get_text(" ", strip=True) if heading else url
    found = []
    for category in soup.select(".registry-category"):
        level = next(
            (
                c.removeprefix("registry-category--")
                for c in category.get("class") or []
                if c.removeprefix("registry-category--") in TIER
            ),
            None,
        )
        if level is None:
            continue  # STAR for AI, partner entries: not CSA STAR levels
        for item in category.select(".c-card__item"):
            name = item.select_one("h3 strong")
            if name is None:
                continue
            marker = _marker(item)
            renewed = _RENEWED.search(item.get_text(" ", strip=True))
            found.append(
                Assessment(
                    level=level,
                    name=name.get_text(" ", strip=True),
                    service=service,
                    renewed=renewed.group(1) if renewed else None,
                    current=marker is None or marker in CURRENT_MARKERS,
                    url=url,
                )
            )
    return found


# ── Lookup ────────────────────────────────────────────────────────────────


def _evidence(organization: str, a: Assessment) -> str:
    kind = "third-party audited" if a.level == LEVEL_2 else "self-assessment"
    renewed = f", created or renewed on {a.renewed}" if a.renewed else ""
    return (
        f"CSA STAR {LEVEL_NAME[a.level]} ({kind}): {a.name} for "
        f"'{a.service}' ({organization}){renewed}. Source: {a.url}"
    )


async def _lookup(vendor: VendorIdentity, client: httpx.AsyncClient) -> dict:
    index = await load_index(client)
    organization, how = match_organization(lookup_names(vendor), index)
    if organization is None:
        return result("ambiguous" if how == "ambiguous" else "not_listed")

    search = await _get(client, REGISTRY, search=organization)
    org_url = urljoin(SITE, organization_path(search.text, organization))
    page = await _get(client, org_url)
    services = service_links(page.text, org_url)

    best: Assessment | None = None
    for checked, (url, _terms) in enumerate(services):
        if checked == MAX_SERVICE_PAGES:
            log.info("csa_star.page_limit", vendor=vendor.name, services=len(services))
            break
        service_page = await _get(client, url)
        for a in assessments(service_page.text, str(service_page.url)):
            if a.current and (best is None or RANK[a.level] > RANK[best.level]):
                best = a
        if best is not None and best.level == LEVEL_2:
            break
    log.info(
        "csa_star.matched",
        vendor=vendor.name,
        organization=organization,
        by=how,
        level=best.level if best else None,
    )
    if best is None:
        return result("lapsed")
    return result("current", TIER[best.level], _evidence(organization, best))


def new_client(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        headers=HEADERS, timeout=TIMEOUT, follow_redirects=True, transport=transport
    )


async def check_csa_star(
    vendor: VendorIdentity, client: httpx.AsyncClient | None = None
) -> dict:
    """
    Returns:
      csa_star_found:    bool
      csa_star_tier:     "VERIFIED_REGISTRY" | "CORROBORATED" | None
      csa_star_evidence: the assessment, its date and its registry page | None
      csa_star_status:   "current" | "lapsed" | "not_listed" | "ambiguous"
                         | "unavailable"
    """
    owned = client is None
    client = client or new_client()
    try:
        found = await _lookup(vendor, client)
    except RegistryUnreadable as e:
        log.warning("csa_star.unavailable", vendor=vendor.name, error=str(e)[:300])
        found = result("unavailable")
    finally:
        if owned:
            await client.aclose()
    log.info(
        "csa_star.checked",
        vendor=vendor.name,
        status=found["csa_star_status"],
        tier=found["csa_star_tier"],
    )
    return found
