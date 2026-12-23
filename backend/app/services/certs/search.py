# backend/app/services/certs/search.py

"""
Web search for certification discovery, used last (ADR 0020).

SearXNG — a self-hosted metasearch engine (docker-compose service
"searxng") — when SEARXNG_URL is set: it asks several engines at once and
returns JSON. Without it, or when it fails, the DDGS library is used, as
before. Either way the result is a list of URLs; nothing from a snippet is
trusted until the page itself is fetched and judged.
"""

import asyncio

import httpx
from ddgs import DDGS

from app.log import get_logger
from app.settings import settings

log = get_logger(__name__)

MAX_RESULTS = 10


# Tests replace this with an httpx.MockTransport
_transport: httpx.AsyncBaseTransport | None = None


async def _searxng(query: str, base_url: str) -> list[str]:
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(15.0, connect=3.0), transport=_transport
    ) as client:
        response = await client.get(
            f"{base_url.rstrip('/')}/search", params={"q": query, "format": "json"}
        )
        response.raise_for_status()
        results = response.json().get("results", [])
    return [r["url"] for r in results if isinstance(r.get("url"), str)][:MAX_RESULTS]


def _ddgs(query: str) -> list[str]:
    results = DDGS().text(query, max_results=MAX_RESULTS)
    return [r.get("href", "") for r in results if r.get("href", "").startswith("http")]


async def search(query: str) -> list[str]:
    """Result URLs for query, best first; [] if every engine fails."""
    if settings.searxng_url:
        try:
            urls = await _searxng(query, settings.searxng_url)
            log.info("cert_web.searched", engine="searxng", results=len(urls))
            return urls
        except (httpx.HTTPError, ValueError) as e:
            log.warning(
                "cert_web.search_failed", engine="searxng", error=type(e).__name__
            )
    try:
        urls = await asyncio.to_thread(_ddgs, query)
        log.info("cert_web.searched", engine="ddgs", results=len(urls))
        return urls
    except Exception as e:  # noqa: BLE001 - a failed search must not stop discovery
        log.warning("cert_web.search_failed", engine="ddgs", error=type(e).__name__)
        return []
