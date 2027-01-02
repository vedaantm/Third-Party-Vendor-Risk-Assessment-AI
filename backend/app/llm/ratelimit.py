# backend/app/llm/ratelimit.py

"""
Model requests wait for tokens instead of sleeping a fixed time (ADR 0049).

Before every live model request (a response-cache hit sends nothing and
waits for nothing), acquire() takes from three token buckets in Redis, all
or none, in one Lua script, so two workers can never both take the last
tokens:

  - the provider's requests per minute, per model
  - the provider's tokens per minute, per model: the request's prompt
    (about 4 characters a token) plus its max_tokens, which is how Groq
    itself counts a request against the limit
  - the org's requests per minute, so one org's burst can't take every
    request the provider allows

Each bucket holds a minute's worth and refills continuously. If any is
short, nothing is taken and the script says how long until all three
would cover the request; the caller sleeps that long and tries again.

A 429 from the provider still happens (another client on the account, a
limit lower than configured): block() then stops every worker's requests
to that model for the Retry-After the provider gave, and the caller's
own retry (agents/retry.py) waits it out as before.

The token-per-minute limit is the one Groq reports in
x-ratelimit-limit-tokens; observe() keeps the latest figure, so a
configured default is only used until the first response.

Priority lanes (ADR 0050): a request from a bulk or monitoring
evaluation goes only while the provider buckets keep
LLM_INTERACTIVE_RESERVE of their size free after it, so a person waiting
on an interactive evaluation always finds room. The lane comes from
lane_scope(), which every workflow step enters.

If Redis is down, requests go straight through and log
ratelimit.unavailable: the provider's own limit is still the final word.
"""

import asyncio
import math
import random
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from redis.exceptions import RedisError

from app.db import tenant
from app.log import get_logger
from app.settings import settings

log = get_logger(__name__)

PREFIX = "vendoriq:ratelimit"
CHARS_PER_TOKEN = 4
# A wait is re-checked at least this often: tokens returned early (a
# bucket resized by observe()) are noticed
MAX_SLEEP_SECONDS = 5.0

# KEYS: the block key, then one hash per bucket.
# ARGV: now (seconds), then capacity, refill per second, cost and reserve
# (what must stay in the bucket after this request) for each bucket.
# Returns the seconds to wait as a string (Lua numbers reach Redis as
# integers): "0" when every bucket was charged.
_ACQUIRE = """
local now = tonumber(ARGV[1])
local blocked = tonumber(redis.call('GET', KEYS[1]) or '0')
if blocked > now then
  return tostring(blocked - now)
end
local n = #KEYS - 1
local levels = {}
local wait = 0
for i = 1, n do
  local capacity = tonumber(ARGV[2 + (i - 1) * 4])
  local rate = tonumber(ARGV[3 + (i - 1) * 4])
  local need = tonumber(ARGV[4 + (i - 1) * 4]) + tonumber(ARGV[5 + (i - 1) * 4])
  local state = redis.call('HMGET', KEYS[i + 1], 'tokens', 'ts')
  local tokens = tonumber(state[1]) or capacity
  local ts = tonumber(state[2]) or now
  tokens = math.min(capacity, tokens + math.max(0, now - ts) * rate)
  levels[i] = tokens
  if tokens < need then
    wait = math.max(wait, (need - tokens) / rate)
  end
end
if wait > 0 then
  return tostring(wait)
end
for i = 1, n do
  local capacity = tonumber(ARGV[2 + (i - 1) * 4])
  local rate = tonumber(ARGV[3 + (i - 1) * 4])
  local cost = tonumber(ARGV[4 + (i - 1) * 4])
  redis.call('HSET', KEYS[i + 1], 'tokens', tostring(levels[i] - cost), 'ts', tostring(now))
  redis.call('EXPIRE', KEYS[i + 1], math.ceil(capacity / rate) + 60)
end
return '0'
"""


async def _redis() -> Any:
    from app.services.cache import _get_redis

    return await _get_redis()


def _block_key(model: str) -> str:
    return f"{PREFIX}:blocked:{model}"


def _limit_key(model: str) -> str:
    return f"{PREFIX}:tpm:{model}"


def estimate_tokens(body: Mapping[str, Any]) -> int:
    """What the provider counts against its per-minute token limit for this request."""
    prompt = sum(len(str(m.get("content") or "")) for m in body.get("messages") or [])
    wanted = body.get("max_tokens") or body.get("max_completion_tokens") or 0
    return math.ceil(prompt / CHARS_PER_TOKEN) + int(wanted)


async def tokens_per_minute(model: str) -> int:
    """The provider's last reported token limit for model, else the configured one."""
    redis = await _redis()
    if redis is not None:
        try:
            seen = await redis.get(_limit_key(model))
            if seen and int(seen) > 0:
                return int(seen)
        except (RedisError, OSError, ValueError) as e:
            log.warning("ratelimit.unavailable", action="read_limit", error=str(e))
    return settings.llm_tokens_per_minute


async def observe(model: str, headers: Mapping[str, str]) -> None:
    """Keep the provider's reported per-minute token limit (Groq: x-ratelimit-limit-tokens)."""
    raw = header(headers, "x-ratelimit-limit-tokens")
    try:
        limit = int(raw) if raw is not None else 0
    except ValueError:
        return
    if limit <= 0:
        return
    redis = await _redis()
    if redis is None:
        return
    try:
        await redis.set(_limit_key(model), limit, ex=24 * 60 * 60)
    except (RedisError, OSError) as e:
        log.warning("ratelimit.unavailable", action="observe", error=str(e))


def header(headers: Mapping[str, str], name: str) -> str | None:
    """
    A provider's header, read directly or as the LLM gateway forwards it
    (LiteLLM prefixes the provider's own headers with "llm_provider-").
    """
    value = headers.get(name)
    if value is None:
        value = headers.get(f"llm_provider-{name}")
    return value


# The lane of the evaluation whose step is running (ADR 0050); None
# outside a workflow step, which counts as interactive
_lane: ContextVar[str | None] = ContextVar("ratelimit_lane", default=None)


@contextmanager
def lane_scope(lane: str | None) -> Iterator[None]:
    token = _lane.set(lane)
    try:
        yield
    finally:
        _lane.reset(token)


def _reserve(capacity: float) -> float:
    """What a bulk or monitoring request must leave in a provider bucket."""
    if _lane.get() in (None, "interactive"):
        return 0.0
    return capacity * settings.llm_interactive_reserve


def _buckets(
    model: str, org: str | None, tpm: int, cost: int
) -> tuple[list[str], list[float]]:
    rpm = settings.llm_requests_per_minute
    keys = [_block_key(model), f"{PREFIX}:rpm:{model}", f"{PREFIX}:tokens:{model}"]
    rpm_reserve, tpm_reserve = _reserve(rpm), _reserve(tpm)
    # A request larger than the whole minute's tokens (less the reserve)
    # could never be covered: it waits for a full bucket, and the provider
    # decides
    args: list[float] = [
        rpm, rpm / 60, 1, min(rpm_reserve, rpm - 1),
        tpm, tpm / 60, min(cost, tpm - tpm_reserve), tpm_reserve,
    ]  # fmt: skip
    if org:
        # The org's own bucket keeps no reserve: it is the org's to spend
        org_rpm = settings.llm_org_requests_per_minute
        keys.append(f"{PREFIX}:org:{org}")
        args += [org_rpm, org_rpm / 60, 1, 0]
    return keys, args


async def try_acquire(model: str, cost: int, now: float | None = None) -> float | None:
    """
    Seconds to wait before the request may go (0: its tokens were taken);
    None when Redis can't be reached (the request goes).
    """
    redis = await _redis()
    if redis is None:
        return None
    now = now if now is not None else time.time()
    tpm = await tokens_per_minute(model)
    keys, args = _buckets(model, tenant.current_org(), tpm, cost)
    try:
        wait = await redis.eval(_ACQUIRE, len(keys), *keys, repr(now), *map(repr, args))
        return max(0.0, float(wait))
    except (RedisError, OSError, ValueError) as e:
        log.warning("ratelimit.unavailable", action="acquire", error=str(e))
        return None


async def acquire(model: str, cost: int) -> float:
    """
    Wait until the provider and the org have tokens for this request, then
    take them. Returns the seconds waited. A wait longer than
    llm_max_wait_seconds lets the request go anyway: the provider's answer
    (a 429 with Retry-After) is then what the caller's retry acts on.
    """
    if not settings.llm_rate_limit:
        return 0.0
    started = time.monotonic()
    while True:
        wait = await try_acquire(model, cost)
        if not wait:
            break
        waited = time.monotonic() - started
        if waited + wait > settings.llm_max_wait_seconds:
            log.warning("ratelimit.wait_too_long", model=model, wait_s=round(wait, 1))
            break
        # A little jitter, so waiting workers don't all retry at the same instant
        await asyncio.sleep(min(wait, MAX_SLEEP_SECONDS) + random.uniform(0, 0.25))
    waited = time.monotonic() - started
    if waited >= 0.5:
        log.info("ratelimit.waited", model=model, waited_s=round(waited, 1), cost=cost)
    return waited


async def block(model: str, seconds: float, now: float | None = None) -> None:
    """After a provider 429: no worker sends model a request for seconds."""
    if seconds <= 0:
        return
    redis = await _redis()
    if redis is None:
        return
    until = (now if now is not None else time.time()) + seconds
    try:
        await redis.set(_block_key(model), repr(until), ex=math.ceil(seconds) + 1)
        log.warning("ratelimit.blocked", model=model, seconds=round(seconds, 1))
    except (RedisError, OSError) as e:
        log.warning("ratelimit.unavailable", action="block", error=str(e))
