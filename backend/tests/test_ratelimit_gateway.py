"""The model rate limiter, the LLM gateway's adapters and the shared hold (ADR 0049)."""

import asyncio

import httpx
import pytest
from conftest import install_fake_redis

from app.db import tenant
from app.llm import capacity, gateway, ratelimit
from app.settings import settings

ORG = "00000000-0000-0000-0000-00000000000a"
MODEL = "openai/gpt-oss-120b"


def run(coro):
    return asyncio.run(coro)


# ── Token buckets ─────────────────────────────────────────


def test_a_request_takes_tokens_and_waits_when_the_minute_is_spent(monkeypatch):
    async def go():
        install_fake_redis(monkeypatch)
        with tenant.tenant_scope(ORG):
            first = await ratelimit.try_acquire(MODEL, 5000, now=1000.0)
            second = await ratelimit.try_acquire(MODEL, 5000, now=1000.0)
            later = await ratelimit.try_acquire(MODEL, 5000, now=1000.0 + second)
        return first, second, later

    first, second, later = run(go())
    assert first == 0
    # 3,000 tokens left of 8,000 a minute: 2,000 more at 133/s
    assert second == pytest.approx(15.0, abs=0.01)
    assert later == 0


def test_a_short_bucket_takes_nothing_from_the_others(monkeypatch):
    """All or none: a request refused for the org's limit leaves the provider's tokens."""
    monkeypatch.setattr(settings, "llm_org_requests_per_minute", 1)

    async def go():
        install_fake_redis(monkeypatch)
        with tenant.tenant_scope(ORG):
            assert await ratelimit.try_acquire(MODEL, 1000, now=0.0) == 0
            assert await ratelimit.try_acquire(MODEL, 1000, now=0.0) > 0  # org spent
        # Another org still has the provider's 7,000 tokens
        with tenant.tenant_scope("00000000-0000-0000-0000-00000000000b"):
            return await ratelimit.try_acquire(MODEL, 7000, now=0.0)

    assert run(go()) == 0


def test_the_providers_reported_token_limit_sizes_the_bucket(monkeypatch):
    async def go():
        install_fake_redis(monkeypatch)
        await ratelimit.observe(
            MODEL, {"llm_provider-x-ratelimit-limit-tokens": "30000"}
        )
        return await ratelimit.tokens_per_minute(MODEL), await ratelimit.try_acquire(
            MODEL, 20000, now=0.0
        )

    assert run(go()) == (30000, 0)


def test_a_429_holds_off_every_worker_for_its_retry_after(monkeypatch):
    async def go():
        install_fake_redis(monkeypatch)
        await ratelimit.block(MODEL, 12.0, now=100.0)
        return await ratelimit.try_acquire(MODEL, 10, now=103.0)

    assert run(go()) == pytest.approx(9.0)


def test_without_redis_requests_go_straight_through():
    assert run(ratelimit.acquire(MODEL, 10_000_000)) < 0.1


def test_the_estimate_counts_the_prompt_and_max_tokens_as_groq_does():
    body = {"messages": [{"role": "user", "content": "x" * 400}], "max_tokens": 2500}
    assert ratelimit.estimate_tokens(body) == 100 + 2500


# ── The gateway's adapters ────────────────────────────────


def test_the_groq_path_is_rewritten_for_the_gateway(monkeypatch):
    monkeypatch.setattr(settings, "llm_gateway_url", "http://litellm:4000")
    request = httpx.Request("POST", "http://litellm:4000/openai/v1/chat/completions")
    run(gateway.rewrite(request))
    assert request.url.path == "/v1/chat/completions"


def test_the_providers_error_body_is_unwrapped():
    """A json_validate_failed 400 is still recognised through the gateway (shape measured)."""
    from app.agents.structured_output import _failed_generation

    class Wrapped(Exception):
        def __init__(self):
            super().__init__("wrapped")
            self.body = {
                "error": {
                    "message": "litellm.BadRequestError: GroqException - Failed to generate JSON.",
                    "type": "invalid_request_error",
                    "param": None,
                    "code": "400",
                    "provider_specific_fields": {
                        "code": "json_validate_failed",
                        "failed_generation": '{"score": 7',
                    },
                }
            }

    error = gateway.unwrap(Wrapped())
    assert error.body["error"]["code"] == "json_validate_failed"
    assert _failed_generation(error) == '{"score": 7'


def test_the_local_model_is_only_in_the_chain_behind_the_gateway(monkeypatch):
    monkeypatch.setattr(settings, "agent_fallback_models", "openai/gpt-oss-20b,local")
    assert settings.agent_fallback_chain == ("openai/gpt-oss-20b",)
    monkeypatch.setattr(settings, "llm_gateway_url", "http://litellm:4000")
    assert settings.agent_fallback_chain == ("openai/gpt-oss-20b", "local")


def test_a_gateway_fallback_answer_marks_the_agents_result(monkeypatch):
    monkeypatch.setattr(settings, "llm_gateway_url", "http://litellm:4000")
    request = httpx.Request("POST", "http://litellm:4000/v1/chat/completions")
    response = httpx.Response(
        200,
        request=request,
        headers={
            "x-litellm-attempted-fallbacks": "1",
            "x-litellm-model-group": "local",
        },
    )

    async def go():
        with gateway.served() as seen:
            await gateway.on_response(response)
        return gateway.mark({"score": 70.0, "model": MODEL}, seen)

    assert run(go()) == {"score": 70.0, "model": "local", "fallback": True}


def test_the_gateway_key_is_required_when_the_gateway_is_on(monkeypatch):
    monkeypatch.setattr(settings, "llm_gateway_url", "http://litellm:4000")
    monkeypatch.setattr(settings, "llm_gateway_key", None)
    with pytest.raises(RuntimeError, match="make gateway-key"):
        gateway.api_key()


# ── The hold, spent by steps side by side ─────────────────


def test_steps_side_by_side_each_spend_their_own_request(monkeypatch):
    """Two workers' copies of one hold: both requests come off the shared figure."""

    async def go():
        install_fake_redis(monkeypatch)
        await capacity.reserve(capacity.Hold("h1", {MODEL: 10}))
        for copy in (
            capacity.Hold("h1", {MODEL: 10}),
            capacity.Hold("h1", {MODEL: 10}),
        ):
            async with capacity.spending(copy):
                await capacity._consume(MODEL)
        return await capacity.reserved(MODEL)

    assert run(go()) == 8
