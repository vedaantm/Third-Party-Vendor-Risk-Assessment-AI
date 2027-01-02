"""
Per-org rate limits and quotas (Phase 1 item 12, ADR 0017).

- The evaluations-per-hour token bucket: a burst up to the hourly rate,
  then one per refill interval, per org, atomically.
- The daily model-token budget: counted per org per UTC day, refusing new
  evaluations once reached, fresh the next day.
- Counting: every model from get_llm() reports its tokens to the current
  metering() scope.
- Redis down: both limits let requests through.
- POST /evaluate: 429 with Retry-After, and nothing queued.
"""

import asyncio
from types import SimpleNamespace

import fakeredis
import pytest
from auth_tokens import ORG, OTHER_ORG
from conftest import install_fake_redis
from test_api import EVALUATE_BODY
from test_decisions import as_, run

from app.api import routes
from app.services import limits
from app.services.companies import identity
from app.settings import settings

NOW = 1_797_400_000.0  # 2026-12-16, mid-morning UTC
ANALYST = "a0000000-0000-4000-8000-0000000000a4"


@pytest.fixture
def redis(monkeypatch):
    """A fake Redis for limits, whatever loop the call runs on."""
    fake = fakeredis.FakeAsyncRedis(decode_responses=True)

    async def get():
        return fake

    monkeypatch.setattr(limits, "_redis", get)
    return fake


@pytest.fixture
def per_hour(monkeypatch):
    def set_(n):
        monkeypatch.setattr(settings, "evaluations_per_hour", n)

    return set_


# ── The bucket ────────────────────────────────────────────


def test_a_burst_up_to_the_hourly_rate_then_wait(redis, per_hour):
    per_hour(3)

    async def go():
        burst = [await limits.take_evaluation(ORG, now=NOW) for _ in range(4)]
        too_soon = await limits.take_evaluation(ORG, now=NOW + 1199)
        refilled = await limits.take_evaluation(
            ORG, now=NOW + 1200
        )  # 3 an hour: one per 1200 s
        return burst, too_soon, refilled

    burst, too_soon, refilled = run(go())
    assert [v.allowed for v in burst] == [True, True, True, False]
    assert burst[3].retry_after == 1200
    assert "3 evaluations an hour" in burst[3].detail
    assert too_soon.allowed is False and too_soon.retry_after == 1
    assert refilled.allowed is True


def test_an_idle_bucket_refills_only_to_its_size(redis, per_hour):
    per_hour(2)

    async def go():
        await limits.take_evaluation(ORG, now=NOW)
        later = NOW + 10 * 3600  # ten hours idle
        return [
            (await limits.take_evaluation(ORG, now=later)).allowed for _ in range(3)
        ]

    assert run(go()) == [True, True, False]


def test_each_org_has_its_own_bucket(redis, per_hour):
    per_hour(1)

    async def go():
        return [
            (await limits.take_evaluation(ORG, now=NOW)).allowed,
            (await limits.take_evaluation(ORG, now=NOW)).allowed,
            (await limits.take_evaluation(OTHER_ORG, now=NOW)).allowed,
        ]

    assert run(go()) == [True, False, True]


def test_requests_at_the_same_moment_never_overdraw(redis, per_hour):
    per_hour(3)

    async def go():
        verdicts = await asyncio.gather(
            *(limits.take_evaluation(ORG, now=NOW) for _ in range(10))
        )
        return sum(v.allowed for v in verdicts)

    assert run(go()) == 3


def test_the_bucket_expires_once_it_would_be_full(redis, per_hour):
    per_hour(4)

    async def go():
        await limits.take_evaluation(ORG, now=NOW)
        return await redis.ttl(limits._bucket_key(ORG))

    assert 3600 < run(go()) <= 3660


# ── The daily budget ──────────────────────────────────────


def test_the_budget_refuses_once_reached_and_resets_at_midnight(redis, monkeypatch):
    monkeypatch.setattr(settings, "llm_tokens_per_day", 1000)

    async def go():
        before = await limits.check_llm_budget(ORG, now=NOW)
        await limits.add_llm_tokens(ORG, 600, now=NOW)
        await limits.add_llm_tokens(ORG, 399, now=NOW)
        just_under = await limits.check_llm_budget(ORG, now=NOW)
        await limits.add_llm_tokens(ORG, 1, now=NOW)
        reached = await limits.check_llm_budget(ORG, now=NOW)
        other_org = await limits.check_llm_budget(OTHER_ORG, now=NOW)
        tomorrow = await limits.check_llm_budget(ORG, now=NOW + 86400)
        return before, just_under, reached, other_org, tomorrow

    before, just_under, reached, other_org, tomorrow = run(go())
    assert (
        before.allowed and just_under.allowed and other_org.allowed and tomorrow.allowed
    )
    assert reached.allowed is False
    assert reached.retry_after == 86400 - int(NOW) % 86400  # until midnight UTC
    assert "1,000 tokens" in reached.detail


def test_over_budget_takes_no_bucket_token(redis, monkeypatch, per_hour):
    per_hour(1)
    monkeypatch.setattr(settings, "llm_tokens_per_day", 10)

    async def go():
        await limits.add_llm_tokens(ORG, 10)
        refused = await limits.check_evaluation(ORG)
        monkeypatch.setattr(settings, "llm_tokens_per_day", 1000)
        return refused, await limits.check_evaluation(ORG)

    refused, then = run(go())
    assert refused.allowed is False and "AI budget" in refused.detail
    assert then.allowed is True  # the bucket's one token was still there


def test_redis_down_lets_everything_through(monkeypatch, per_hour):
    per_hour(1)  # conftest: Redis is down unless a test installs one

    async def go():
        await limits.add_llm_tokens(ORG, 10**9)
        return [await limits.check_evaluation(ORG) for _ in range(3)]

    assert all(v.allowed for v in run(go()))


def test_a_redis_error_mid_call_also_lets_it_through(monkeypatch):
    class Broken:
        async def eval(self, *args):
            raise ConnectionError("gone")

        async def get(self, key):
            raise ConnectionError("gone")

    async def get():
        return Broken()

    monkeypatch.setattr(limits, "_redis", get)
    assert run(limits.check_evaluation(ORG)).allowed is True


# ── Counting model tokens ─────────────────────────────────


def llm_result(total=None, legacy=None):
    message = SimpleNamespace(usage_metadata={"total_tokens": total} if total else None)
    return SimpleNamespace(
        generations=[[SimpleNamespace(message=message)]],
        llm_output={"token_usage": {"total_tokens": legacy}} if legacy else None,
    )


def test_tokens_inside_metering_are_added_to_the_org(redis):
    async def go():
        async with limits.metering(ORG):
            limits.usage_meter.on_llm_end(llm_result(total=120))
            limits.usage_meter.on_llm_end(llm_result(legacy=30))
        limits.usage_meter.on_llm_end(llm_result(total=999))  # outside: nobody's
        return await limits.llm_tokens_used(ORG), await limits.llm_tokens_used(
            OTHER_ORG
        )

    assert run(go()) == (150, 0)


def test_tokens_are_counted_even_when_the_work_fails(redis):
    async def go():
        with pytest.raises(RuntimeError):
            async with limits.metering(ORG):
                limits.usage_meter.on_llm_end(llm_result(total=70))
                raise RuntimeError("agent crashed")
        return await limits.llm_tokens_used(ORG)

    assert run(go()) == 70


def test_tokens_from_worker_threads_count_too(redis):
    """Agents may run model calls in threads (asyncio.to_thread)."""

    async def go():
        async with limits.metering(ORG):
            await asyncio.to_thread(limits.usage_meter.on_llm_end, llm_result(total=40))
        return await limits.llm_tokens_used(ORG)

    assert run(go()) == 40


def test_every_model_reports_to_the_meter():
    from app.llm.config import get_llm

    assert limits.usage_meter in get_llm().callbacks


# ── POST /evaluate ────────────────────────────────────────


@pytest.fixture
def queued(monkeypatch):
    calls = []

    async def record(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(routes, "_run_evaluation_pipeline", record)
    return calls


def evaluate(client, org=ORG):
    return client.post(
        "/api/v1/evaluate", json=EVALUATE_BODY, headers=as_(ANALYST, "analyst", org=org)
    )


def test_over_the_hourly_limit_is_429_with_retry_after(
    db, client, redis, per_hour, queued
):
    per_hour(2)
    assert [evaluate(client).status_code for _ in range(2)] == [202, 202]
    refused = evaluate(client)
    assert refused.status_code == 429
    assert 1 <= int(refused.headers["retry-after"]) <= 1800
    assert "2 evaluations an hour" in refused.json()["detail"]
    assert len(queued) == 2
    assert (
        evaluate(client, org=OTHER_ORG).status_code == 202
    )  # another org is unaffected


def test_over_the_daily_budget_is_429(db, client, redis, monkeypatch, queued):
    monkeypatch.setattr(settings, "llm_tokens_per_day", 500)
    run(limits.add_llm_tokens(ORG, 500))
    refused = evaluate(client)
    assert refused.status_code == 429
    assert "AI budget" in refused.json()["detail"]
    assert int(refused.headers["retry-after"]) >= 1
    assert queued == []


def test_install_fake_redis_also_feeds_limits(monkeypatch):
    """The shared client from conftest is what limits uses by default."""

    async def go():
        fake = install_fake_redis(monkeypatch)
        await limits.add_llm_tokens(ORG, 5)
        return await fake.get(limits._tokens_key(ORG, __import__("time").time()))

    assert run(go()) == "5"


# ── Where the meter runs ──────────────────────────────────


def test_an_evaluations_model_tokens_count_against_its_org(redis, monkeypatch):
    """Each workflow step that calls a model meters its tokens for the job's org (ADR 0049)."""
    from app.orchestrator import pipeline
    from app.workflows import activities

    async def agent(name, state):
        limits.usage_meter.on_llm_end(llm_result(total=321))
        return {"score": 80.0}, None

    monkeypatch.setattr(pipeline, "run_agent", agent)
    inp = {
        "job_id": "j",
        "evaluation_id": "e",
        "org_id": ORG,
        "vendor": identity.unlisted("Okta").as_dict(),
        "client_profile": {},
        "weights": {},
        "hold": {},
    }

    async def go():
        await activities.run_agent(inp, "financial", {})
        return await limits.llm_tokens_used(ORG)

    assert run(go()) == 321


def test_document_extraction_tokens_count_against_its_org(redis, monkeypatch):
    from app.services.documents import pipeline

    async def parse(document_id):
        limits.usage_meter.on_llm_end(llm_result(total=77))

    monkeypatch.setattr(pipeline, "_parse", parse)

    async def go():
        await pipeline.parse_document("doc-1", ORG)
        return await limits.llm_tokens_used(ORG)

    assert run(go()) == 77


# ── Model capacity, checked before an evaluation starts (ADR 0021) ──


def capacity_left(**left):
    """Requests left per model, as if Groq had just reported them."""
    import time

    from app.llm import capacity

    names = {
        "big": "openai/gpt-oss-120b",
        "small": "openai/gpt-oss-20b",
        "qwen": "qwen/qwen3.8-27b",
    }
    for short, remaining in left.items():
        capacity._local[names[short]] = capacity.Observation(
            100, remaining, time.time()
        )


def jobs(db):
    from sqlalchemy import select

    from app.db.models import Job

    async def go():
        async with db.inspect() as s:
            return (await s.execute(select(Job.job_id))).scalars().all()

    return run(go())


def test_without_the_capacity_to_finish_it_is_503_and_nothing_starts(
    db, client, redis, per_hour, queued
):
    capacity_left(big=3, small=4, qwen=50)  # agents need 10 on 120b then 20b
    per_hour(1)
    refused = evaluate(client)
    assert refused.status_code == 503
    assert 1 <= int(refused.headers["retry-after"]) <= 86400
    detail = refused.json()["detail"]
    assert (
        "capacity" in detail
        and "analysis agents" in detail
        and "try again in about" in detail
    )
    assert queued == [] and jobs(db) == []
    # The refusal did not use the org's one evaluation this hour
    capacity_left(big=100)
    assert evaluate(client).status_code == 202


def test_an_evaluation_spills_onto_the_fallback_model_when_it_must(
    db, client, redis, queued
):
    capacity_left(big=6, small=100, qwen=100)
    assert evaluate(client).status_code == 202
    [call] = queued
    assert call["hold"].hold_id == call["evaluation_id"]
    # Three agents on 120b; two on 20b, which also takes the judge's three
    assert call["hold"].requests == {"openai/gpt-oss-120b": 6, "openai/gpt-oss-20b": 7}


def test_held_requests_are_not_promised_to_the_next_evaluation(
    db, client, redis, queued
):
    capacity_left(big=15, small=0, qwen=100)
    assert evaluate(client).status_code == 202
    assert evaluate(client).status_code == 503  # 5 left once the first's 10 are held


def test_refused_by_the_orgs_own_limit_gives_the_held_requests_back(
    db, client, redis, per_hour, queued
):
    from app.llm import capacity

    capacity_left(big=100, small=100, qwen=100)
    per_hour(1)
    assert evaluate(client).status_code == 202
    assert evaluate(client).status_code == 429
    assert run(capacity.reserved("openai/gpt-oss-120b")) == 10  # only the queued one's


def test_an_unknown_account_starts_evaluations(db, client, redis, queued):
    """Nothing observed yet (a fresh process, Redis empty): allowed; the first call records."""
    assert evaluate(client).status_code == 202
