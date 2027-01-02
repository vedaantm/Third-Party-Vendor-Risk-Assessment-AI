# backend/app/llm/capacity.py

"""
How many model requests the Groq account has left (ADR 0021).

Every Groq model has its own requests-per-day limit (100 on this
account's free tier, read from the API, not assumed). Groq refills it as a
token bucket: limit / 24 h, one request every 14.4 minutes at 100 a day.
That is measured: 86 left reported "3h21m36s" to full (14 x 14.4 min), and
0 left reported Retry-After 864 s.

So the system can know, not guess, whether an evaluation can finish:

  - record(): a response hook on the shared HTTP client (llm/config.py)
    stores each response's x-ratelimit-limit-requests and
    x-ratelimit-remaining-requests per model: in Redis, shared by every
    API process, and in memory for when Redis is down.
  - available(): the last observation plus the refill since, capped at
    the limit.
  - reserve() / holding(): an evaluation that starts holds the requests
    it will need, so two starting together cannot both count the same last
    requests. Each request it makes shrinks its hold (it now shows in
    Groq's remaining figure instead); each hold is its own Redis key with
    an expiry, so a crashed evaluation's hold disappears on its own.

Nothing observed yet for a model means unknown, and unknown is allowed:
the first call records the real figure.
"""

import asyncio
import json
import math
import time
import uuid
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

import httpx
from redis.exceptions import RedisError

from app.llm.ratelimit import header, observe
from app.log import get_logger

log = get_logger(__name__)

DAY_SECONDS = 24 * 60 * 60
PREFIX = "vendoriq:llm"
RESERVATION_TTL_SECONDS = 30 * 60  # a crashed evaluation's hold expires
# Sent by the LLM gateway (LiteLLM) only on an answer from its cache (measured)
GATEWAY_CACHE_HIT = "x-litellm-cache-key"


@dataclass(frozen=True)
class Observation:
    limit: int  # requests per day
    remaining: int
    at: float  # unix seconds

    @property
    def per_second(self) -> float:
        return self.limit / DAY_SECONDS

    def available(self, now: float) -> float:
        refilled = max(0.0, now - self.at) * self.per_second
        return min(float(self.limit), self.remaining + refilled)

    def seconds_until(self, needed: float, now: float) -> float:
        missing = needed - self.available(now)
        if missing <= 0:
            return 0.0
        if needed > self.limit:
            return math.inf
        return missing / self.per_second


_local: dict[str, Observation] = {}
_local_holds: dict[tuple[str, str], int] = {}  # (model, hold id) -> requests


def parse(headers: Any, now: float) -> Observation | None:
    # Read directly from Groq, or as the LLM gateway forwards them (ADR 0049)
    try:
        limit = int(header(headers, "x-ratelimit-limit-requests"))  # type: ignore[arg-type]
        remaining = int(header(headers, "x-ratelimit-remaining-requests"))  # type: ignore[arg-type]
    except (KeyError, TypeError, ValueError):
        return None
    if limit <= 0:
        return None
    return Observation(limit, max(0, min(remaining, limit)), now)


def model_of(request: httpx.Request) -> str | None:
    try:
        body = json.loads(request.content or b"{}")
    except (ValueError, httpx.RequestNotRead):
        return None
    model = body.get("model") if isinstance(body, dict) else None
    return model if isinstance(model, str) else None


async def _redis() -> Any:
    from app.services.cache import _get_redis

    return await _get_redis()


def _key(model: str) -> str:
    return f"{PREFIX}:capacity:{model}"


def _hold_key(model: str, hold_id: str) -> str:
    return f"{PREFIX}:reserved:{model}:{hold_id}"


async def record(model: str, observation: Observation) -> None:
    previous = _local.get(model)
    if previous is None or observation.at >= previous.at:
        _local[model] = observation
    redis = await _redis()
    if redis is None:
        return
    try:
        await redis.hset(
            _key(model),
            mapping={
                "limit": observation.limit,
                "remaining": observation.remaining,
                "at": repr(observation.at),
            },
        )
        await redis.expire(_key(model), 2 * DAY_SECONDS)
    except (RedisError, OSError) as e:
        log.warning("capacity.unavailable", action="record", error=str(e))


async def on_response(response: httpx.Response) -> None:
    """httpx response hook: record the rate-limit headers of a chat completion."""
    if "/chat/completions" not in response.request.url.path:
        return
    model = model_of(response.request)
    observation = parse(response.headers, time.time())
    if GATEWAY_CACHE_HIT in response.headers:
        return  # the LLM gateway answered from its cache: nothing was spent
    if model:
        await _consume(model)
        await observe(model, response.headers)
    if model and observation:
        await record(model, observation)
        if observation.remaining == 0:
            log.warning("capacity.exhausted", model=model, limit=observation.limit)


async def observation(model: str) -> Observation | None:
    redis = await _redis()
    if redis is not None:
        try:
            data = await redis.hgetall(_key(model))
            if data:
                return Observation(
                    int(data["limit"]), int(data["remaining"]), float(data["at"])
                )
        except (RedisError, OSError, KeyError, ValueError) as e:
            log.warning("capacity.unavailable", action="read", error=str(e))
    return _local.get(model)


async def reserved(model: str) -> int:
    """Requests that running evaluations still hold on model."""
    redis = await _redis()
    if redis is not None:
        try:
            total = 0
            async for key in redis.scan_iter(match=_hold_key(model, "*"), count=200):
                total += int(await redis.get(key) or 0)
            return total
        except (RedisError, OSError, ValueError) as e:
            log.warning("capacity.unavailable", action="reserved", error=str(e))
    return sum(n for (m, _), n in _local_holds.items() if m == model)


async def available(model: str, now: float | None = None) -> float | None:
    """
    Requests the model can take now, less what other running evaluations
    hold (the caller's own hold is its to spend); None if unknown.
    """
    seen = await observation(model)
    if seen is None:
        return None
    own = _current_hold.get()
    mine = own.requests.get(model, 0) if own is not None else 0
    held_by_others = max(0, await reserved(model) - mine)
    return seen.available(now if now is not None else time.time()) - held_by_others


async def _set_hold(model: str, hold_id: str, amount: int) -> None:
    if amount > 0:
        _local_holds[(model, hold_id)] = amount
    else:
        _local_holds.pop((model, hold_id), None)
    redis = await _redis()
    if redis is None:
        return
    try:
        if amount > 0:
            await redis.set(
                _hold_key(model, hold_id), amount, ex=RESERVATION_TTL_SECONDS
            )
        else:
            await redis.delete(_hold_key(model, hold_id))
    except (RedisError, OSError) as e:
        log.warning("capacity.unavailable", action="hold", error=str(e))


@dataclass
class Hold:
    """What one evaluation still holds, per model; shrinks as it makes requests."""

    hold_id: str
    requests: dict[str, int]


_current_hold: ContextVar[Hold | None] = ContextVar(
    "vendoriq_capacity_hold", default=None
)


async def reserve(hold: Hold) -> None:
    for model, amount in hold.requests.items():
        await _set_hold(model, hold.hold_id, amount)


async def release(hold: Hold) -> None:
    for model in list(hold.requests):
        hold.requests[model] = 0
        await _set_hold(model, hold.hold_id, 0)


@asynccontextmanager
async def holding(hold: Hold) -> AsyncIterator[None]:
    """
    Inside, each request made counts against hold (so it is not counted
    twice: once in Groq's remaining figure, once as held). Released at the
    end, whatever happens; a crash leaves keys that expire on their own.
    """
    token = _current_hold.set(hold)
    try:
        yield
    finally:
        _current_hold.reset(token)
        await release(hold)


@asynccontextmanager
async def spending(hold: Hold) -> AsyncIterator[None]:
    """
    Like holding(), but the hold is not released at the end: one step of
    an evaluation workflow spends from the hold its later steps still use
    (ADR 0049); the last step releases it.
    """
    token = _current_hold.set(hold)
    try:
        yield
    finally:
        _current_hold.reset(token)


# KEYS[1] a hold; one request spent. Atomic, so steps running side by side
# in different workers each take their own request off the shared figure.
_TAKE_ONE = """
local left = redis.call('DECR', KEYS[1])
if left <= 0 then
  redis.call('DEL', KEYS[1])
end
return left
"""


async def _consume(model: str) -> None:
    hold = _current_hold.get()
    if hold is None or hold.requests.get(model, 0) <= 0:
        return
    hold.requests[model] -= 1
    redis = await _redis()
    if redis is None:
        await _set_hold(model, hold.hold_id, hold.requests[model])
        return
    try:
        await redis.eval(_TAKE_ONE, 1, _hold_key(model, hold.hold_id))
    except (RedisError, OSError) as e:
        log.warning("capacity.unavailable", action="hold", error=str(e))


# ─── Planning an evaluation ───────────────────────────────────────────────────


@dataclass(frozen=True)
class Need:
    """
    requests to be made on chain: the first model, then its fallbacks in
    order, in whole units (an agent's two calls run on one model: one left
    over on a model is no use to it).
    """

    label: str
    chain: tuple[str, ...]
    requests: int
    unit: int = 1


@dataclass
class Plan:
    hold: Hold
    short: list[str]  # labels of needs the chain cannot cover now
    retry_after: int = 0  # seconds until every need can be covered

    @property
    def ok(self) -> bool:
        return not self.short


async def plan(needs: list[Need], hold_id: str, now: float | None = None) -> Plan:
    """
    Assign each need's requests to its chain's models, first model first.
    Unknown capacity (nothing observed yet) is assumed sufficient.
    """
    now = now if now is not None else time.time()
    left_on: dict[str, float | None] = {}
    holds: dict[str, int] = {}
    short: list[str] = []
    waits: list[float] = []
    for need in needs:
        missing = need.requests
        for model in need.chain:
            if model not in left_on:
                left_on[model] = await available(model, now)
            left = left_on[model]
            fits = (
                missing
                if left is None
                else math.floor(max(0.0, left) / need.unit) * need.unit
            )
            take = min(missing, fits)
            if take:
                holds[model] = holds.get(model, 0) + take
                if left is not None:
                    left_on[model] = left - take
                missing -= take
            if not missing:
                break
        if missing:
            short.append(need.label)
            waits.append(await _seconds_until_covered(need, now))
    retry = max(waits, default=0.0)
    return Plan(Hold(hold_id, holds), short, 0 if not short else _whole_seconds(retry))


async def _seconds_until_covered(need: Need, now: float) -> float:
    """When the first model of the chain alone could cover need (the soonest single model)."""
    best = math.inf
    for model in need.chain:
        seen = await observation(model)
        if seen is None:
            return 0.0
        best = min(best, seen.seconds_until(need.requests + await reserved(model), now))
    return best


def _whole_seconds(seconds: float) -> int:
    if math.isinf(seconds):
        return DAY_SECONDS
    return max(1, math.ceil(seconds))


LOCK_KEY = f"{PREFIX}:planning"
LOCK_TTL_MS = 10_000  # a crashed planner's lock frees itself
LOCK_WAIT_SECONDS = 5.0
_local_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = (
    weakref.WeakKeyDictionary()
)


def _local_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _local_locks.get(loop)
    if lock is None:
        lock = _local_locks[loop] = asyncio.Lock()
    return lock


@asynccontextmanager
async def _planning_lock() -> AsyncIterator[None]:
    """
    One planner at a time: in this process always, across processes while
    Redis is up. Without it two evaluations starting together could both be
    promised the same last requests. If the shared lock cannot be had in
    time, planning goes ahead: Groq's own limit is still the final word.
    """
    async with _local_lock():
        redis = await _redis()
        token = uuid.uuid4().hex
        held = False
        if redis is not None:
            deadline = time.monotonic() + LOCK_WAIT_SECONDS
            try:
                while not (
                    held := bool(
                        await redis.set(LOCK_KEY, token, nx=True, px=LOCK_TTL_MS)
                    )
                ):
                    if time.monotonic() >= deadline:
                        log.warning("capacity.lock_timeout")
                        break
                    await asyncio.sleep(0.05)
            except (RedisError, OSError) as e:
                log.warning("capacity.unavailable", action="lock", error=str(e))
        try:
            yield
        finally:
            if held and redis is not None:
                try:
                    if await redis.get(LOCK_KEY) == token:
                        await redis.delete(LOCK_KEY)
                except (RedisError, OSError) as e:
                    log.warning("capacity.unavailable", action="unlock", error=str(e))


async def secure(needs: list[Need], hold_id: str, now: float | None = None) -> Plan:
    """plan(), and if every need is covered, reserve its hold, as one step."""
    async with _planning_lock():
        result = await plan(needs, hold_id, now)
        if result.ok:
            await reserve(result.hold)
    if result.ok:
        log.info("capacity.reserved", hold_id=hold_id, requests=result.hold.requests)
    else:
        log.warning(
            "capacity.short",
            hold_id=hold_id,
            short=result.short,
            retry_after=result.retry_after,
        )
    return result
