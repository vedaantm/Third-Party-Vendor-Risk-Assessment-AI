# backend/app/services/limits.py
"""
Per-org rate limits and quotas (Phase 1 item 12, ADR 0017)
==========================================================

Two limits, both kept in Redis and shared by every API process:

1. **Evaluations per hour**: a token bucket per org. It holds up to
   EVALUATIONS_PER_HOUR tokens and refills continuously at that many per
   hour. Each POST /evaluate takes one; with none left the answer is 429
   with Retry-After (seconds until the next token). A quiet org can start a
   burst of evaluations at once, but over time no more than the hourly rate.
   The read-refill-take runs as one Lua script, so two requests at the same
   moment can't both take the last token.

2. **LLM tokens per day**: a counter per org per UTC day. Every model call
   made for an org (evaluations, document extraction) adds its
   total_tokens. A new evaluation is refused (429) once the day's total has
   reached LLM_TOKENS_PER_DAY. One that is already running is allowed to
   finish, so the budget can be overshot by up to one evaluation's worth.

How tokens are counted: get_llm() attaches UsageMeter to every model.
Background work for an org runs inside metering(org_id), which collects
what its calls used and adds it to the day's counter when the work ends,
even if it failed.

If Redis is down, both limits let requests through and log
`limits.unavailable`: a limit outage shouldn't stop evaluations. ADR 0017
explains the trade-off.
"""

import math
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler
from redis.exceptions import RedisError

from app.llm import response_cache
from app.log import get_logger
from app.settings import settings

log = get_logger(__name__)

PREFIX = "vendoriq:limits"
DAY_SECONDS = 24 * 60 * 60

# KEYS[1] bucket; ARGV capacity, refill per second, now (seconds).
# Returns {allowed (0/1), retry_after_seconds, tokens_left} as strings
# (Redis truncates Lua numbers to integers).
_TAKE = """
local capacity = tonumber(ARGV[1])
local per_second = tonumber(ARGV[2])
local now = tonumber(ARGV[3])
local state = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(state[1])
local ts = tonumber(state[2])
if tokens == nil or ts == nil then
  tokens = capacity
  ts = now
end
if now > ts then
  tokens = math.min(capacity, tokens + (now - ts) * per_second)
end
local allowed = 0
local retry = 0
if tokens >= 1 then
  tokens = tokens - 1
  allowed = 1
else
  retry = (1 - tokens) / per_second
end
redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'ts', tostring(math.max(now, ts)))
redis.call('EXPIRE', KEYS[1], math.ceil(capacity / per_second) + 60)
return {tostring(allowed), tostring(retry), tostring(tokens)}
"""


async def _redis() -> Any:
    """The shared Redis client, or None when Redis is down (app/services/cache.py)."""
    from app.services.cache import _get_redis

    return await _get_redis()


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    retry_after: int = 0  # whole seconds, for the Retry-After header
    detail: str | None = None


ALLOWED = Verdict(True)


def _bucket_key(org_id: str) -> str:
    return f"{PREFIX}:evaluations:{org_id}"


def _day(now: float) -> str:
    return datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%d")


def _tokens_key(org_id: str, now: float) -> str:
    return f"{PREFIX}:llm_tokens:{org_id}:{_day(now)}"


def _seconds_to_midnight(now: float) -> int:
    return max(1, DAY_SECONDS - int(now) % DAY_SECONDS)


async def take_evaluation(org_id: str, now: float | None = None) -> Verdict:
    """Take one evaluation from the org's hourly bucket."""
    capacity = settings.evaluations_per_hour
    redis = await _redis()
    if redis is None:
        log.warning("limits.unavailable", limit="evaluations_per_hour")
        return ALLOWED
    try:
        allowed, retry, _left = await redis.eval(
            _TAKE,
            1,
            _bucket_key(org_id),
            capacity,
            capacity / 3600,
            now if now is not None else time.time(),
        )
    except (RedisError, OSError) as e:  # OSError: ConnectionError, timeouts
        log.warning("limits.unavailable", limit="evaluations_per_hour", error=str(e))
        return ALLOWED
    if allowed == "1":
        return ALLOWED
    retry_after = max(1, math.ceil(float(retry)))
    log.info("limits.evaluations_exceeded", retry_after=retry_after)
    return Verdict(
        False,
        retry_after,
        f"Your organisation has reached its limit of {capacity} evaluations an hour. "
        f"Try again in {retry_after} seconds.",
    )


async def llm_tokens_used(org_id: str, now: float | None = None) -> int | None:
    """Today's (UTC) total for the org; None when Redis is down."""
    redis = await _redis()
    if redis is None:
        return None
    try:
        value = await redis.get(
            _tokens_key(org_id, now if now is not None else time.time())
        )
    except (RedisError, OSError) as e:  # OSError: ConnectionError, timeouts
        log.warning("limits.unavailable", limit="llm_tokens_per_day", error=str(e))
        return None
    return int(value or 0)


async def check_llm_budget(org_id: str, now: float | None = None) -> Verdict:
    now = now if now is not None else time.time()
    used = await llm_tokens_used(org_id, now)
    if used is None:
        log.warning("limits.unavailable", limit="llm_tokens_per_day")
        return ALLOWED
    budget = settings.llm_tokens_per_day
    if used < budget:
        return ALLOWED
    retry_after = _seconds_to_midnight(now)
    log.info("limits.llm_budget_exceeded", used=used, budget=budget)
    return Verdict(
        False,
        retry_after,
        f"Your organisation has used today's AI budget ({budget:,} tokens). "
        "It resets at midnight UTC.",
    )


async def add_llm_tokens(org_id: str, tokens: int, now: float | None = None) -> None:
    if tokens <= 0:
        return
    redis = await _redis()
    if redis is None:
        log.warning(
            "limits.unavailable", limit="llm_tokens_per_day", lost_tokens=tokens
        )
        return
    key = _tokens_key(org_id, now if now is not None else time.time())
    try:
        await redis.incrby(key, tokens)
        await redis.expire(key, 2 * DAY_SECONDS)  # kept a day past, then gone
    except (RedisError, OSError) as e:  # OSError: ConnectionError, timeouts
        log.warning("limits.unavailable", limit="llm_tokens_per_day", error=str(e))


async def check_evaluation(org_id: str) -> Verdict:
    """
    Whether the org may start an evaluation now. The budget is checked
    first, so a refused request doesn't use up a bucket token.
    """
    budget = await check_llm_budget(org_id)
    if not budget.allowed:
        return budget
    return await take_evaluation(org_id)


# ─── Counting model tokens ────────────────────────────────────────────────────


class _Meter:
    def __init__(self) -> None:
        self.tokens = 0

    def add(self, tokens: int) -> None:
        self.tokens += tokens


_meter: ContextVar[_Meter | None] = ContextVar("vendoriq_llm_meter", default=None)


def _total_tokens(response: Any) -> int:
    """total_tokens from a LangChain LLMResult, wherever the provider put it."""
    total = 0
    replayed = False
    for generations in getattr(response, "generations", None) or []:
        for generation in generations:
            # A replayed eval answer (ADR 0026) spent nothing today
            if (getattr(generation, "generation_info", None) or {}).get(
                response_cache.HIT
            ):
                replayed = True
                continue
            usage = getattr(
                getattr(generation, "message", None), "usage_metadata", None
            )
            if usage and usage.get("total_tokens"):
                total += int(usage["total_tokens"])
    if total or replayed:
        return total
    usage = (getattr(response, "llm_output", None) or {}).get("token_usage") or {}
    return int(usage.get("total_tokens") or 0)


class UsageMeter(BaseCallbackHandler):
    """Adds each model call's tokens to the current metering() scope, if any."""

    def on_llm_end(self, response: Any, **kwargs: Any) -> None:
        meter = _meter.get()
        if meter is not None:
            meter.add(_total_tokens(response))


usage_meter = UsageMeter()


@asynccontextmanager
async def metering(org_id: str) -> AsyncIterator[None]:
    """Count the model tokens used inside, and add them to org_id's day."""
    meter = _Meter()
    reset = _meter.set(meter)
    try:
        yield
    finally:
        _meter.reset(reset)
        await add_llm_tokens(org_id, meter.tokens)
        if meter.tokens:
            log.info("limits.llm_tokens_used", tokens=meter.tokens)
