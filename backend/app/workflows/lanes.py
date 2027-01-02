# backend/app/workflows/lanes.py

"""
Priority lanes and per-org fairness (ADR 0050).

Every evaluation runs in one of three lanes, each its own Temporal task
queue with its own workers, so a bulk import of 500 vendors never sits in
front of the one a person is waiting for:

  interactive   someone is watching the job (the default)
  bulk          imports and batch re-assessments
  monitoring    scheduled re-checks

Within a lane, an org runs at most ORG_MAX_RUNNING_EVALUATIONS at once: a
Redis sorted set per (org, lane) of job ids, each with the time its
lease runs out. The workflow's first step takes a place (acquire_slot),
and persist or mark_failed gives it back; a lease whose worker died runs
out after LEASE_SECONDS. A job with no free place does not hold a worker
while it waits: the step fails with SlotBusy and Temporal retries it later
(workflow.py), so the other orgs' jobs pass it.

Redis down means no limit, never a stopped evaluation.
"""

import time
from typing import Any, Literal, get_args

from redis.exceptions import RedisError

from app.log import get_logger
from app.settings import settings

log = get_logger(__name__)

Lane = Literal["interactive", "bulk", "monitoring"]
LANES: tuple[str, ...] = get_args(Lane)
DEFAULT: Lane = "interactive"

PREFIX = "vendoriq:slots"
# Longer than any evaluation runs; a crashed one's place is free after this
LEASE_SECONDS = 6 * 60 * 60

# KEYS[1]: the (org, lane) set. ARGV: now, cap, lease end, job id.
# 1 when the job holds a place (already or now), else 0.
_TAKE = """
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', ARGV[1])
if redis.call('ZSCORE', KEYS[1], ARGV[4]) or redis.call('ZCARD', KEYS[1]) < tonumber(ARGV[2]) then
  redis.call('ZADD', KEYS[1], ARGV[3], ARGV[4])
  redis.call('EXPIRE', KEYS[1], math.ceil(tonumber(ARGV[3]) - tonumber(ARGV[1])) + 60)
  return 1
end
return 0
"""


class SlotBusy(RuntimeError):
    """The org already runs its most evaluations in this lane: try again shortly."""


def queue(lane: str) -> str:
    """The Temporal task queue of lane."""
    if lane not in LANES:
        raise ValueError(f"unknown lane {lane!r}; one of {', '.join(LANES)}")
    return f"{settings.temporal_task_queue}-{lane}"


def _key(org_id: str, lane: str) -> str:
    return f"{PREFIX}:{org_id}:{lane}"


async def _redis() -> Any:
    from app.services.cache import _get_redis

    return await _get_redis()


async def take(org_id: str, lane: str, job_id: str, now: float | None = None) -> bool:
    """Whether job_id holds one of its org's places in lane (Redis down: yes)."""
    redis = await _redis()
    if redis is None:
        return True
    now = now if now is not None else time.time()
    try:
        held = await redis.eval(
            _TAKE,
            1,
            _key(org_id, lane),
            repr(now),
            settings.org_max_running_evaluations,
            repr(now + LEASE_SECONDS),
            job_id,
        )
    except (RedisError, OSError) as e:
        log.warning("slots.unavailable", action="take", error=str(e))
        return True
    return bool(int(held))


async def give_back(org_id: str, lane: str, job_id: str) -> None:
    redis = await _redis()
    if redis is None:
        return
    try:
        await redis.zrem(_key(org_id, lane), job_id)
    except (RedisError, OSError) as e:
        log.warning("slots.unavailable", action="give_back", error=str(e))
