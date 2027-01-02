# backend/app/services/intel_cache.py

"""
The shared intelligence cache (ADR 0050): public facts about a vendor,
kept in Redis so every org, API process and worker that evaluates the same
company within a short time reads the world once.

  financials   market data, revenue, years in operation     24 h
  compliance   OFAC screening, legal and recent news          1 h

Only public data goes in: nothing here depends on the org asking, its
client profile, or its documents. The key is the company
(VendorIdentity.cache_key), not the name typed, plus for compliance the
industry the scraper was told, since that is part of its answer.

A result that shows a collector failed (OFAC unreachable, no market data
at all) is never written: it would stand for the whole TTL in place of an
answer a retry could get. Redis down means no cache, never a failure.
"""

import json
from typing import Any

from redis.exceptions import RedisError

from app.log import get_logger
from app.settings import settings

log = get_logger(__name__)

PREFIX = "vendoriq:intel"
# Bumped whenever a collector changes what it returns, so an answer from
# the old code is never served
VERSION = 1

FINANCIALS = "financials"
COMPLIANCE = "compliance"


def ttl(kind: str) -> int:
    if kind == FINANCIALS:
        return settings.intel_cache_financials_ttl_seconds
    return settings.intel_cache_compliance_ttl_seconds


def key(kind: str, *parts: str | None) -> str:
    body = ":".join((p or "-").strip().lower() for p in parts)
    return f"{PREFIX}:v{VERSION}:{kind}:{body}"


def worth_keeping(kind: str, value: dict) -> bool:
    """Whether value is a real answer, not the trace of a collector that failed."""
    if kind == FINANCIALS:
        # Nothing but the (empty) source list: every collector came back
        # empty, which a rate-limited Yahoo also looks like
        return any(k != "_sources" for k in value)
    return value.get("ofac_status") not in (None, "unavailable")


async def _redis() -> Any:
    from app.services.cache import _get_redis

    return await _get_redis()


async def read(kind: str, cache_key: str) -> dict | None:
    if not settings.intel_cache:
        return None
    redis = await _redis()
    if redis is None:
        return None
    try:
        raw = await redis.get(cache_key)
    except RedisError as e:
        log.warning("intel_cache.read_failed", kind=kind, error=str(e))
        return None
    if raw is None:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    log.info("intel_cache.hit", kind=kind)
    return value if isinstance(value, dict) else None


async def write(kind: str, cache_key: str, value: dict) -> None:
    """value must already be plain JSON (sources.plain)."""
    if not settings.intel_cache or not worth_keeping(kind, value):
        return
    redis = await _redis()
    if redis is None:
        return
    try:
        await redis.set(cache_key, json.dumps(value), ex=ttl(kind))
    except RedisError as e:
        log.warning("intel_cache.write_failed", kind=kind, error=str(e))
