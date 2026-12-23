# backend/app/services/companies/gleif.py

"""
Registered companies from GLEIF, the global register of legal entities
(ADR 0023): free, no key, and it covers companies with no stock listing,
private ones included, as long as they have an LEI.

Asked live (api.gleif.org), only for what the directory does not hold,
and cached for a day. Its answers are never chosen automatically: a name
like "Vanta" matches five unrelated registered companies (none of them
Vanta Inc., which has no LEI), so a GLEIF company is used only when the
user picks it.
"""

import json
from typing import Any

import httpx

from app.log import get_logger

log = get_logger(__name__)

API = "https://api.gleif.org/api/v1/lei-records"
HEADERS = {
    "User-Agent": "VendorIQ-company-directory/1.0",
    "Accept": "application/vnd.api+json",
}
TIMEOUT = httpx.Timeout(5.0, connect=3.0)
CACHE_SECONDS = 24 * 60 * 60
PAGE_SIZE = 10
_PREFIX = "vendoriq:gleif"

# Tests swap in an httpx.MockTransport
_transport: httpx.AsyncBaseTransport | None = None


class Unavailable(Exception):
    """GLEIF could not be asked (down, slow, or limiting us)."""


def _entry(record: dict) -> dict | None:
    attributes = record.get("attributes", {})
    entity = attributes.get("entity", {})
    if entity.get("status") != "ACTIVE":
        return None  # dissolved or merged away
    lei = record.get("id")
    name = (entity.get("legalName") or {}).get("name")
    if not lei or not name:
        return None
    others = [n.get("name") for n in entity.get("otherNames") or [] if n.get("name")]
    return {
        "company_id": f"lei:{lei}",
        "name": name,
        "also_known_as": others[:5],
        "country": (entity.get("legalAddress") or {}).get("country"),
        "cik": None,
        "lei": lei,
        "website": None,
        "listings": [],
        "primary_listing": None,
        "kind": "registered",
        # LAPSED: the company exists but has not renewed its LEI record
        "registration_status": (attributes.get("registration") or {}).get("status"),
    }


async def _cache() -> Any:
    from app.services.cache import _get_redis

    return await _get_redis()


async def _cached(key: str) -> list[dict] | None:
    redis = await _cache()
    if redis is None:
        return None
    try:
        raw = await redis.get(key)
        return json.loads(raw) if raw else None
    except Exception as e:  # noqa: BLE001 - a cache problem never fails the lookup
        log.warning("gleif.cache_failed", error=str(e))
        return None


async def _store(key: str, value: list[dict]) -> None:
    redis = await _cache()
    if redis is None:
        return
    try:
        await redis.set(key, json.dumps(value), ex=CACHE_SECONDS)
    except Exception as e:  # noqa: BLE001
        log.warning("gleif.cache_failed", error=str(e))


async def _get(params: dict) -> list[dict]:
    # GLEIF allows about 60 requests a minute per client; a refusal (429)
    # is Unavailable, and answers are cached for a day
    async with httpx.AsyncClient(timeout=TIMEOUT, transport=_transport) as client:
        try:
            response = await client.get(API, params=params, headers=HEADERS)
        except httpx.HTTPError as e:
            raise Unavailable(f"{type(e).__name__}: {e}") from e
    if response.status_code != 200:
        raise Unavailable(f"HTTP {response.status_code}")
    try:
        data = response.json().get("data") or []
    except ValueError as e:
        raise Unavailable("not JSON") from e
    return [entry for record in data if (entry := _entry(record))]


async def search(text: str) -> list[dict]:
    """Active registered companies whose legal name contains text. Raises Unavailable."""
    text = " ".join(text.split())
    key = f"{_PREFIX}:search:{text.lower()}"
    cached = await _cached(key)
    if cached is not None:
        return cached
    found = await _get({"filter[entity.legalName]": text, "page[size]": PAGE_SIZE})
    await _store(key, found)
    return found


async def get(lei: str) -> dict | None:
    """One registered company by LEI, or None. Raises Unavailable."""
    lei = lei.strip().upper()
    if len(lei) != 20 or not lei.isalnum():
        return None
    key = f"{_PREFIX}:lei:{lei}"
    cached = await _cached(key)
    if cached is not None:
        return cached[0] if cached else None
    found = await _get({"filter[lei]": lei})
    await _store(key, found[:1])
    return found[0] if found else None
