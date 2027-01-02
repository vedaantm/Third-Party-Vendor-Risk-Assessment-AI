# backend/app/services/idempotency.py

"""
Safe retries for POST /evaluate (ADR 0051).

A client sends an Idempotency-Key header (any string it makes, such as a
UUID per form submission). The first request with that key runs; for 24
hours, a repeat with the same key and the same body gets the first
request's 202 response again instead of a second evaluation. A double
click, a retry after a dropped connection or a proxy's replay then starts
one job, not two.

Keys are per org and per user, so one user's key can never return another
user's job. While the first request is still being accepted, a repeat gets
409 (try again in a second). The same key with a different body is a
client bug: 422. A request that is refused (429, 503, a validation error)
frees its key, so the client may retry with it.

In Redis under vendoriq:idem:<org>:<sha256(user, key)>. A claim is taken
with SET NX and a short lease, and only its holder, identified by a random
token, may complete or free it. If Redis is down, the request runs
unguarded and that is logged: a possible duplicate costs tokens, whereas
refusing every evaluation while Redis is down would stop the product.
"""

import hashlib
import json
import re
import secrets
from dataclasses import dataclass
from typing import Any

from redis.exceptions import RedisError

from app.log import get_logger

log = get_logger(__name__)

PREFIX = "vendoriq:idem"
TTL_SECONDS = 24 * 60 * 60
# Accepting an evaluation takes well under a second; a claim outlives a
# request that died mid-way by at most this long
CLAIM_SECONDS = 120
HEADER = "Idempotency-Key"
KEY_PATTERN = re.compile(r"^[\x21-\x7e]{1,255}$")  # printable ASCII, no spaces

# Replace the record only if this claim still holds it (ARGV: token, value, ttl)
_COMPLETE = """
local raw = redis.call('GET', KEYS[1])
if not raw then return 0 end
if cjson.decode(raw)['token'] ~= ARGV[1] then return 0 end
redis.call('SET', KEYS[1], ARGV[2], 'EX', tonumber(ARGV[3]))
return 1
"""

# Delete the record only if this claim still holds it (ARGV: token)
_RELEASE = """
local raw = redis.call('GET', KEYS[1])
if not raw then return 0 end
if cjson.decode(raw)['token'] ~= ARGV[1] then return 0 end
redis.call('DEL', KEYS[1])
return 1
"""


class InvalidKey(ValueError):
    """The header is not 1–255 printable ASCII characters."""


class InProgress(RuntimeError):
    """A request with this key is still being accepted."""


class Mismatch(RuntimeError):
    """This key was used with a different request body."""


@dataclass(frozen=True)
class Replay:
    """The first request's response, to send again."""

    status: int
    body: dict[str, Any]


@dataclass(frozen=True)
class Claim:
    """This request holds the key until it completes or releases it."""

    redis_key: str
    fingerprint: str
    token: str


def check(key: str) -> str:
    if not KEY_PATTERN.fullmatch(key):
        raise InvalidKey(
            f"{HEADER} must be 1 to 255 printable ASCII characters, no spaces"
        )
    return key


def body_hash(body: Any) -> str:
    """The request body in a fixed form, hashed: the same body, the same value."""
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def redis_key(org_id: str, user_id: str, key: str) -> str:
    # The key is hashed: it is the client's string, of any content
    digest = hashlib.sha256(f"{user_id}\0{key}".encode()).hexdigest()
    return f"{PREFIX}:{org_id}:{digest}"


async def _redis() -> Any:
    from app.services.cache import _get_redis

    return await _get_redis()


async def begin(
    org_id: str, user_id: str, key: str, request_hash: str
) -> Claim | Replay | None:
    """
    A Claim when this request should run, a Replay when it already has,
    None when Redis can't be reached (run unguarded). Raises InProgress or
    Mismatch.
    """
    redis = await _redis()
    if redis is None:
        log.warning("idempotency.unavailable", reason="redis not configured")
        return None
    name = redis_key(org_id, user_id, key)
    token = secrets.token_hex(16)
    pending = json.dumps(
        {"state": "pending", "fingerprint": request_hash, "token": token}
    )
    try:
        # Twice: the record seen can expire between the SET and the GET
        for _ in range(2):
            if await redis.set(name, pending, nx=True, ex=CLAIM_SECONDS):
                return Claim(name, request_hash, token)
            raw = await redis.get(name)
            if raw is None:
                continue
            record = json.loads(raw)
            if record.get("fingerprint") != request_hash:
                raise Mismatch(f"this {HEADER} was used with a different request")
            if record.get("state") != "done":
                raise InProgress(
                    f"a request with this {HEADER} is still being accepted"
                )
            log.info("idempotency.replayed")
            return Replay(int(record["status"]), record["body"])
        raise InProgress(f"a request with this {HEADER} is still being accepted")
    except RedisError as e:
        log.warning("idempotency.unavailable", error=str(e))
        return None


async def complete(claim: Claim, status: int, body: dict[str, Any]) -> None:
    """Keep the response for 24 hours, for repeats of this key."""
    record = json.dumps(
        {
            "state": "done",
            "fingerprint": claim.fingerprint,
            "token": claim.token,
            "status": status,
            "body": body,
        }
    )
    try:
        redis = await _redis()
        if redis is not None:
            await redis.eval(
                _COMPLETE, 1, claim.redis_key, claim.token, record, TTL_SECONDS
            )
    except RedisError as e:
        # The job is queued either way; only a repeat could now start another
        log.warning("idempotency.complete_failed", error=str(e))


async def release(claim: Claim) -> None:
    """Free the key: the request was refused, so a retry with it may run."""
    try:
        redis = await _redis()
        if redis is not None:
            await redis.eval(_RELEASE, 1, claim.redis_key, claim.token)
    except RedisError as e:
        # The claim's short lease frees it anyway
        log.warning("idempotency.release_failed", error=str(e))
