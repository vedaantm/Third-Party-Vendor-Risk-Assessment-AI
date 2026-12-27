# backend/app/services/certs/search.py

"""
Web search for certification discovery, used last (ADR 0020).

SearXNG — a self-hosted metasearch engine (docker-compose service
"searxng") — when SEARXNG_URL is set: it asks several engines at once and
returns JSON. Without it, or when it fails, the DDGS library is used, as
before. Either way the result is a list of URLs; nothing from a snippet is
trusted until the page itself is fetched and judged.

No results is an answer only when an engine answered. SearXNG returns an
empty list, not an error, when its engines are blocked (a CAPTCHA, "too
many requests"), and it names them in unresponsive_engines: that is a
failure, and when every engine fails search raises SearchUnavailable so
the caller can say the web was not searched (ADR 0030).
"""

import asyncio

import httpx
from ddgs import DDGS

from app.log import get_logger
from app.settings import settings

log = get_logger(__name__)

MAX_RESULTS = 10


class SearchUnavailable(Exception):
    """Every search engine failed: there are no results to trust, not zero."""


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
        data = response.json()
    urls = [r["url"] for r in data.get("results", []) if isinstance(r.get("url"), str)]
    blocked = data.get("unresponsive_engines") or []
    if not urls and blocked:
        names = ", ".join(
            str(e[0] if isinstance(e, list | tuple) and e else e) for e in blocked
        )
        raise SearchUnavailable(f"SearXNG engines did not answer: {names}")
    return urls[:MAX_RESULTS]


def _ddgs(query: str) -> list[str]:
    results = DDGS().text(query, max_results=MAX_RESULTS)
    return [r.get("href", "") for r in results if r.get("href", "").startswith("http")]


async def search(query: str) -> list[str]:
    """Result URLs for query, best first; SearchUnavailable if every engine fails."""
    if settings.searxng_url:
        try:
            urls = await _searxng(query, settings.searxng_url)
            log.info("cert_web.searched", engine="searxng", results=len(urls))
            return urls
        except (httpx.HTTPError, ValueError, SearchUnavailable) as e:
            log.warning(
                "cert_web.search_failed",
                engine="searxng",
                error=type(e).__name__,
                detail=str(e)[:200],
            )
    try:
        urls = await asyncio.to_thread(_ddgs, query)
        log.info("cert_web.searched", engine="ddgs", results=len(urls))
        return urls
    except Exception as e:  # any DDGS failure means no engine answered
        log.warning("cert_web.search_failed", engine="ddgs", error=type(e).__name__)
        raise SearchUnavailable(
            f"every search engine failed (DDGS: {type(e).__name__})"
        ) from e
