# backend/app/services/certs/fetch.py

"""
Fetching a vendor's pages for certification discovery (ADR 0020).

The URLs come from outside — a vendor's listed website, search results,
links on its pages — so every request, and every redirect hop, is checked
before it is made:

  - http or https on the default port only;
  - the host must resolve only to public addresses: no loopback, private,
    link-local (cloud metadata at 169.254.169.254) or reserved ranges;
  - the site's robots.txt must allow it;
  - responses stop at MAX_BYTES; HTML and PDF only.

Pages are turned into plain text — image alt text included, since trust
pages often show certifications only as badges — plus their links, for one
hop of "compliance" links. What a reader of the page cannot see (hidden
elements, comments, invisible characters) is removed first
(app/guardrails/clean.py, ADR 0044), links included.
"""

import asyncio
import ipaddress
import re
import socket
import urllib.parse
import urllib.robotparser
from dataclasses import dataclass, field
from io import BytesIO
from typing import Self

import httpx
from bs4 import BeautifulSoup
from pypdf import PdfReader

from app.guardrails.clean import drop_hidden, strip_invisible
from app.log import get_logger
from app.services.certs.patterns import Page

log = get_logger(__name__)

MAX_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 4
CONCURRENCY = 4
TIMEOUT = httpx.Timeout(10.0, connect=5.0)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/pdf;q=0.9,*/*;q=0.5",
    "Accept-Language": "en-US,en;q=0.9",
}

# Where vendors publish their certifications, tried before any search
TRUST_PATHS = (
    "/trust",
    "/trust-center",
    "/security",
    "/compliance",
    "/security/compliance",
    "/legal/compliance",
    "/certifications",
)
TRUST_SUBDOMAINS = ("trust", "security", "compliance")

_COMPLIANCE_LINK = re.compile(
    r"complian|certif|attestation|soc[\s\-_]?2|iso[\s\-_]?27001|trust[\s\-_]?cent|fedramp",
    re.IGNORECASE,
)


class BlockedURL(Exception):
    """The URL may not be fetched."""


@dataclass
class FetchedPage:
    url: str
    text: str
    links: list[tuple[str, str]] = field(
        default_factory=list
    )  # (absolute URL, link text)

    def page(self) -> Page:
        return Page(self.url, self.text)


def url_key(url: str) -> str:
    """The same page however it is written: no fragment, no trailing slash."""
    return url.split("#")[0].rstrip("/")


def host_of(url: str) -> str:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host.removeprefix("www.")


def on_domain(url: str, domain: str) -> bool:
    host = host_of(url)
    return host == domain or host.endswith("." + domain)


def trust_page_urls(domain: str) -> list[str]:
    urls = [f"https://{sub}.{domain}/" for sub in TRUST_SUBDOMAINS]
    urls += [f"https://www.{domain}{path}" for path in TRUST_PATHS]
    return urls


def is_trust_page(url: str, domain: str) -> bool:
    """
    One of the pages trust_page_urls names for domain (compliance.workday.com,
    www.vendor.com/trust), however it was reached. A vendor's trust page
    lists what it holds; a services page that lists "SOC 2 | ISO 27001" may
    list what it sells.
    """
    host = host_of(url)
    if host in {f"{sub}.{domain}" for sub in TRUST_SUBDOMAINS}:
        return True
    path = urllib.parse.urlsplit(url).path.rstrip("/")
    return host == domain and path in TRUST_PATHS


def compliance_links(page: FetchedPage, domain: str) -> list[str]:
    """Links on page, on the vendor's domain, that look like they lead to certifications."""
    found = []
    for url, label in page.links:
        if on_domain(url, domain) and (
            _COMPLIANCE_LINK.search(url) or _COMPLIANCE_LINK.search(label)
        ):
            found.append(url.split("#")[0])
    return list(dict.fromkeys(found))


async def resolve(host: str) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(
        host, None, type=socket.SOCK_STREAM
    )
    return [str(info[4][0]) for info in infos]


async def check_public(url: str) -> None:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise BlockedURL(f"not an http(s) URL: {url}")
    if parts.port not in (None, 80, 443):
        raise BlockedURL(f"non-default port: {url}")
    try:
        addresses = await resolve(parts.hostname)
    except socket.gaierror as e:
        raise BlockedURL(f"does not resolve: {parts.hostname}") from e
    if not addresses:
        raise BlockedURL(f"does not resolve: {parts.hostname}")
    for address in addresses:
        if not ipaddress.ip_address(address).is_global:
            raise BlockedURL(f"{parts.hostname} resolves to a non-public address")


def html_to_text(html: str, base_url: str) -> tuple[str, list[tuple[str, str]]]:
    soup = BeautifulSoup(html, "html.parser")
    removed = drop_hidden(soup)
    if removed:
        log.info("guardrail.hidden_removed", url=base_url, elements=removed)
    for tag in soup(["svg"]):
        tag.decompose()
    for img in soup.find_all("img"):
        alt = img.get("alt")
        if isinstance(alt, str) and alt.strip():
            img.replace_with(f" {alt} ")
    links = []
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if isinstance(href, str) and not href.startswith(
            ("mailto:", "tel:", "javascript:")
        ):
            links.append(
                (urllib.parse.urljoin(base_url, href), a.get_text(" ", strip=True))
            )
    return " ".join(strip_invisible(soup.get_text(separator=" ")).split()), links


def pdf_to_text(content: bytes) -> str:
    reader = PdfReader(BytesIO(content))
    return " ".join(
        " ".join(strip_invisible(p.extract_text() or "").split()) for p in reader.pages
    )


class Fetcher:
    """One discovery run's HTTP client, robots.txt cache and visited set."""

    def __init__(
        self, client: httpx.AsyncClient | None = None, max_pages: int | None = None
    ) -> None:
        # Pages one run may request (ADR 0048); past it, URLs are skipped
        if max_pages is None:
            from app.settings import settings  # not at import: scripts use this module

            max_pages = settings.max_pages_per_vendor
        self.page_budget = max_pages
        self._client = client or httpx.AsyncClient(
            headers=HEADERS, timeout=TIMEOUT, follow_redirects=False
        )
        self._own_client = client is None
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}
        self._limit = asyncio.Semaphore(CONCURRENCY)
        self.visited: list[str] = []  # every URL fetched with a page of text

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc) -> None:
        if self._own_client:
            await self._client.aclose()

    async def _allowed(self, url: str) -> bool:
        parts = urllib.parse.urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self._robots:
            parser = None
            try:
                body = await self._get(f"{origin}/robots.txt", max_bytes=512 * 1024)
                if body is not None and body[0] == 200:
                    parser = urllib.robotparser.RobotFileParser()
                    parser.parse(body[2].decode("utf-8", "replace").splitlines())
            except (httpx.HTTPError, BlockedURL):
                pass  # no readable robots.txt: allowed
            self._robots[origin] = parser
        parser = self._robots[origin]
        return parser is None or parser.can_fetch(USER_AGENT, url)

    async def _get(
        self, url: str, max_bytes: int | None = None
    ) -> tuple[int, str, bytes, str] | None:
        """GET with redirects followed by hand, each hop checked. (status, type, body, final URL)."""
        max_bytes = max_bytes or MAX_BYTES
        for _ in range(MAX_REDIRECTS + 1):
            await check_public(url)
            async with self._client.stream("GET", url) as response:
                if response.is_redirect and "location" in response.headers:
                    url = urllib.parse.urljoin(url, response.headers["location"])
                    continue
                declared = int(response.headers.get("content-length") or 0)
                if declared > max_bytes:
                    log.info("cert_web.too_large", url=url, bytes=declared)
                    return None
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > max_bytes:
                        log.info("cert_web.too_large", url=url)
                        return None
                return (
                    response.status_code,
                    response.headers.get("content-type", ""),
                    bytes(body),
                    url,
                )
        log.info("cert_web.too_many_redirects", url=url)
        return None

    async def fetch(self, url: str) -> FetchedPage | None:
        async with self._limit:
            try:
                if not await self._allowed(url):
                    log.info("cert_web.robots_disallowed", url=url)
                    return None
                got = await self._get(url)
            except BlockedURL as e:
                log.warning("cert_web.blocked", url=url, reason=str(e))
                return None
            except httpx.HTTPError as e:
                log.debug("cert_web.fetch_failed", url=url, error=type(e).__name__)
                return None
        if got is None or got[0] != 200:
            return None
        _, content_type, body, final_url = got
        links: list[tuple[str, str]] = []
        try:
            if "pdf" in content_type or final_url.lower().endswith(".pdf"):
                text = pdf_to_text(body)
            elif "html" in content_type or "text/plain" in content_type:
                text, links = html_to_text(body.decode("utf-8", "replace"), final_url)
            else:
                return None
        except Exception as e:  # noqa: BLE001 - a malformed PDF raises anything; skip the page
            log.warning("cert_web.parse_failed", url=final_url, error=type(e).__name__)
            return None
        if not text:
            return None
        if url_key(final_url) not in map(url_key, self.visited):
            self.visited.append(final_url)
        return FetchedPage(final_url, text, links)

    async def fetch_many(self, urls: list[str]) -> list[FetchedPage]:
        first: dict[str, str] = {}
        for u in urls:
            first.setdefault(url_key(u), u)
        unique = list(first.values())
        if len(unique) > self.page_budget:
            log.warning(
                "cert_web.page_budget_reached",
                requested=len(unique),
                allowed=self.page_budget,
                skipped=unique[self.page_budget :],
            )
            unique = unique[: self.page_budget]
        self.page_budget -= len(unique)
        results = await asyncio.gather(*(self.fetch(u) for u in unique))
        pages, seen = [], set()
        for page in results:
            if (
                page and url_key(page.url) not in seen
            ):  # two URLs can redirect to one page
                seen.add(url_key(page.url))
                pages.append(page)
        return pages
