"""
Model capacity (app/llm/capacity.py, ADR 0021): what the Groq account has
left per model, read from its rate-limit headers; holds that stop two
evaluations counting the same last requests; and the plan POST /evaluate
checks before it starts one.
"""

import asyncio
import json
import math

import fakeredis
import httpx
import pytest

from app.llm import capacity
from app.llm.capacity import DAY_SECONDS, Hold, Need, Observation

T0 = 1_800_000_000.0  # a fixed "now"
PER_REQUEST = DAY_SECONDS / 100  # 864 s: one request at 100 a day


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def redis(monkeypatch):
    fake = fakeredis.FakeAsyncRedis(decode_responses=True)

    async def get():
        return fake

    monkeypatch.setattr(capacity, "_redis", get)
    return fake


def seen(model, remaining, limit=100, at=T0):
    capacity._local[model] = Observation(limit, remaining, at)


# ── The estimate ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "elapsed, expected",
    [
        (0, 10.0),
        (PER_REQUEST, 11.0),  # one request back every 14.4 minutes
        (PER_REQUEST * 5.5, 15.5),
        (DAY_SECONDS * 3, 100.0),  # never above the limit
        (-60, 10.0),  # a clock behind the observation adds nothing
    ],
)
def test_requests_refill_at_the_limit_per_day(elapsed, expected):
    assert Observation(100, 10, T0).available(T0 + elapsed) == pytest.approx(expected)


def test_measured_groq_figures_agree_with_the_model():
    """86 left reported 3h21m36s to full; 0 left reported Retry-After 864 s."""
    assert Observation(100, 86, T0).seconds_until(100, T0) == pytest.approx(
        3 * 3600 + 21 * 60 + 36
    )
    assert Observation(100, 0, T0).seconds_until(1, T0) == pytest.approx(864)


def test_seconds_until():
    obs = Observation(100, 10, T0)
    assert obs.seconds_until(5, T0) == 0
    assert obs.seconds_until(12, T0) == pytest.approx(2 * PER_REQUEST)
    assert math.isinf(obs.seconds_until(101, T0))  # more than the limit: never


@pytest.mark.parametrize(
    "headers, expected",
    [
        (
            {
                "x-ratelimit-limit-requests": "100",
                "x-ratelimit-remaining-requests": "42",
            },
            Observation(100, 42, T0),
        ),
        (
            {
                "x-ratelimit-limit-requests": "100",
                "x-ratelimit-remaining-requests": "250",
            },
            Observation(100, 100, T0),
        ),  # clamped
        (
            {
                "x-ratelimit-limit-requests": "100",
                "x-ratelimit-remaining-requests": "-3",
            },
            Observation(100, 0, T0),
        ),
        ({"x-ratelimit-limit-requests": "100"}, None),
        (
            {
                "x-ratelimit-limit-requests": "lots",
                "x-ratelimit-remaining-requests": "1",
            },
            None,
        ),
        (
            {"x-ratelimit-limit-requests": "0", "x-ratelimit-remaining-requests": "0"},
            None,
        ),
        ({}, None),
    ],
)
def test_parse(headers, expected):
    assert capacity.parse(httpx.Headers(headers), T0) == expected


def test_unknown_model_is_unknown_not_zero():
    assert run(capacity.available("never/seen")) is None


# ── Recording ─────────────────────────────────────────────────────────────────


def test_record_is_shared_through_redis(redis):
    async def go():
        await capacity.record("m", Observation(100, 7, T0))
        capacity._local.clear()  # another process: nothing in memory
        return await capacity.observation("m"), await redis.ttl(capacity._key("m"))

    obs, ttl = run(go())
    assert obs == Observation(100, 7, T0) and 0 < ttl <= 2 * DAY_SECONDS


def test_without_redis_the_process_still_knows():
    run(capacity.record("m", Observation(100, 7, T0)))
    assert run(capacity.observation("m")) == Observation(100, 7, T0)


def test_an_older_observation_does_not_replace_a_newer_one_in_memory():
    run(capacity.record("m", Observation(100, 7, T0)))
    run(capacity.record("m", Observation(100, 50, T0 - 60)))
    assert capacity._local["m"].remaining == 7


def test_a_broken_redis_falls_back_to_memory(monkeypatch):
    class Broken:
        async def hset(self, *a, **k):
            raise ConnectionError("down")

        async def hgetall(self, *a):
            raise ConnectionError("down")

        def scan_iter(self, **k):
            raise ConnectionError("down")

        async def set(self, *a, **k):
            raise ConnectionError("down")

    async def get():
        return Broken()

    monkeypatch.setattr(capacity, "_redis", get)

    async def go():
        await capacity.record("m", Observation(100, 7, T0))
        await capacity.reserve(Hold("e", {"m": 2}))
        return await capacity.available("m", T0)

    assert run(go()) == 5


def chat_client():
    def answer(request):
        return httpx.Response(
            200,
            json={},
            headers={
                "x-ratelimit-limit-requests": "100",
                "x-ratelimit-remaining-requests": "61",
            },
        )

    return httpx.AsyncClient(
        transport=httpx.MockTransport(answer),
        event_hooks={"response": [capacity.on_response]},
    )


def test_the_response_hook_records_each_chat_completion():
    async def go():
        async with chat_client() as client:
            await client.post(
                "https://api.groq.com/openai/v1/chat/completions",
                content=json.dumps({"model": "openai/gpt-oss-120b"}),
            )
            await client.get(
                "https://api.groq.com/openai/v1/models"
            )  # not a completion

    run(go())
    assert capacity._local["openai/gpt-oss-120b"].remaining == 61
    assert list(capacity._local) == ["openai/gpt-oss-120b"]


def test_the_shared_llm_client_carries_the_hook():
    from app.llm.config import _http_client, get_llm

    async def go():
        llm = get_llm(model_id="openai/gpt-oss-120b")
        return llm.http_async_client, _http_client()

    client, again = run(go())
    assert client is again  # one per event loop
    assert capacity.on_response in client.event_hooks["response"]


# ── Holds ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("use_redis", [True, False])
def test_other_evaluations_holds_are_subtracted_not_ones_own(use_redis, request):
    if use_redis:
        request.getfixturevalue("redis")
    seen("m", 20)

    async def go():
        mine, theirs = Hold("mine", {"m": 6}), Hold("theirs", {"m": 4})
        await capacity.reserve(mine)
        await capacity.reserve(theirs)
        outside = await capacity.available("m", T0)
        async with capacity.holding(mine):
            inside = await capacity.available("m", T0)
        after = await capacity.available("m", T0)
        return outside, inside, after

    assert run(go()) == (10, 16, 16)  # mine released at the end; theirs still held


def test_each_request_made_inside_a_hold_shrinks_it(redis):
    async def go():
        hold = Hold("e", {"openai/gpt-oss-120b": 3})
        await capacity.reserve(hold)
        async with capacity.holding(hold), chat_client() as client:
            for _ in range(2):
                await client.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    content=json.dumps({"model": "openai/gpt-oss-120b"}),
                )
            during = await capacity.reserved("openai/gpt-oss-120b")
        return hold.requests, during, await capacity.reserved("openai/gpt-oss-120b")

    requests, during, after = run(go())
    assert during == 1 and after == 0 and requests == {"openai/gpt-oss-120b": 0}


def test_requests_beyond_the_hold_do_not_go_negative(redis):
    async def go():
        hold = Hold("e", {"m": 1})
        async with capacity.holding(hold):
            for _ in range(3):
                await capacity._consume("m")
            return dict(hold.requests)

    assert run(go()) == {"m": 0}


def test_a_hold_is_released_when_the_run_fails(redis):
    async def go():
        hold = Hold("e", {"m": 5})
        await capacity.reserve(hold)
        with pytest.raises(RuntimeError):
            async with capacity.holding(hold):
                raise RuntimeError("pipeline crashed")
        return await capacity.reserved("m"), await redis.keys("*reserved*")

    assert run(go()) == (0, [])


def test_a_crashed_processes_hold_expires(redis):
    async def go():
        await capacity.reserve(Hold("e", {"m": 5}))
        return await redis.ttl(capacity._hold_key("m", "e"))

    assert 0 < run(go()) <= capacity.RESERVATION_TTL_SECONDS


# ── Planning ──────────────────────────────────────────────────────────────────

AGENTS = Need("analysis agents", ("big", "small"), 10, unit=2)
JUDGE = Need("certification checks", ("judge", "backup"), 2)


def test_unknown_capacity_is_assumed_sufficient():
    plan = run(capacity.plan([AGENTS, JUDGE], "e", T0))
    assert plan.ok and plan.hold.requests == {"big": 10, "judge": 2}


def test_requests_spill_to_the_next_model_in_whole_units():
    seen("big", 5)  # room for two agents (4); the fifth request is no use
    seen("small", 100)
    plan = run(capacity.plan([AGENTS], "e", T0))
    assert plan.ok and plan.hold.requests == {"big": 4, "small": 6}


def test_short_when_the_whole_chain_cannot_cover_it():
    seen("big", 3)
    seen("small", 5, at=T0)
    plan = run(capacity.plan([AGENTS, JUDGE], "e", T0))
    assert not plan.ok and plan.short == ["analysis agents"]
    # The soonest single model to reach 10: "small" needs 5 more requests
    assert plan.retry_after == math.ceil(5 * PER_REQUEST)


def test_needs_sharing_a_model_are_not_promised_the_same_requests():
    seen("shared", 3)
    first, second = Need("a", ("shared",), 2), Need("b", ("shared",), 2)
    plan = run(capacity.plan([first, second], "e", T0))
    assert plan.short == ["b"]


def test_a_need_larger_than_any_limit_waits_a_day_not_forever():
    seen("big", 100)
    plan = run(capacity.plan([Need("huge", ("big",), 101)], "e", T0))
    assert not plan.ok and plan.retry_after == DAY_SECONDS


def test_secure_reserves_so_the_next_evaluation_sees_less(redis):
    seen("big", 15)
    seen("small", 0)

    async def go():
        first = await capacity.secure([AGENTS], "first", T0)
        second = await capacity.secure([AGENTS], "second", T0)
        return first, second

    first, second = run(go())
    assert first.ok and first.hold.requests == {"big": 10}
    assert not second.ok  # 5 left, and "small" has none


def test_secure_reserves_nothing_when_short(redis):
    seen("big", 1)
    seen("small", 1)

    async def go():
        result = await capacity.secure([AGENTS], "e", T0)
        return result, await redis.keys("*reserved*")

    result, keys = run(go())
    assert not result.ok and keys == []


@pytest.mark.parametrize("use_redis", [True, False])
def test_concurrent_secures_never_overcommit(use_redis, request):
    if use_redis:
        request.getfixturevalue("redis")
    seen("big", 25)
    seen("small", 0)

    async def go():
        return await asyncio.gather(
            *(capacity.secure([AGENTS], f"e{i}", T0) for i in range(5))
        )

    plans = run(go())
    assert sum(p.ok for p in plans) == 2  # 25 left covers two evaluations of 10


def test_the_planning_lock_is_released(redis):
    async def go():
        await capacity.secure([AGENTS], "e", T0)
        return await redis.get(capacity.LOCK_KEY)

    assert run(go()) is None


def test_a_stuck_shared_lock_delays_but_does_not_block(redis, monkeypatch):
    monkeypatch.setattr(capacity, "LOCK_WAIT_SECONDS", 0.1)

    async def go():
        await redis.set(capacity.LOCK_KEY, "someone-else", px=60_000)
        result = await capacity.secure([AGENTS], "e", T0)
        return result, await redis.get(capacity.LOCK_KEY)

    result, lock = run(go())
    assert result.ok and lock == "someone-else"  # not ours to delete


def test_a_lock_that_expired_and_was_taken_over_is_left_alone(redis, monkeypatch):
    real_plan = capacity.plan

    async def slow_plan(*args, **kwargs):
        await redis.set(capacity.LOCK_KEY, "next-planner")  # ours expired; theirs now
        return await real_plan(*args, **kwargs)

    monkeypatch.setattr(capacity, "plan", slow_plan)

    async def go():
        await capacity.secure([AGENTS], "e", T0)
        return await redis.get(capacity.LOCK_KEY)

    assert run(go()) == "next-planner"


def test_planners_in_one_process_queue_without_polling_redis(redis, monkeypatch):
    seen("big", 100)
    polls = []
    real_sleep = asyncio.sleep

    async def sleep(seconds):
        polls.append(seconds)
        await real_sleep(seconds)

    monkeypatch.setattr(capacity.asyncio, "sleep", sleep)

    async def go():
        await asyncio.gather(
            *(capacity.secure([AGENTS], f"e{i}", T0) for i in range(5))
        )

    run(go())
    assert polls == []
