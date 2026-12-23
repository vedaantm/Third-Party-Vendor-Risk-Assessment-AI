"""
Agents through the model provider's rate limits (app/agents/retry.py,
ADR 0019): per-minute limits are waited out, daily limits fall back to the
smaller model or fail with a message a user can act on.
"""

import asyncio
from types import SimpleNamespace

import groq
import httpx
import pytest

from app.agents import retry
from app.agents.retry import (
    ModelQuotaExhausted,
    is_daily_limit,
    rate_limit_wait,
    run_agent_with_retry,
)
from app.llm.config import current_model
from app.settings import settings

DAILY = (
    "Error code: 429 - Rate limit reached for model `openai/gpt-oss-120b` in organization "
    "`org_x` service tier `on_demand` on tokens per day (TPD): Limit 200000, Used 199500, "
    "Requested 1800. Please try again in 9m32.4s."
)


@pytest.fixture
def sleeps(monkeypatch):
    recorded = []

    async def sleep(seconds):
        recorded.append(seconds)

    monkeypatch.setattr(retry, "asyncio", SimpleNamespace(sleep=sleep))
    return recorded


def flaky(*errors, result="ok"):
    remaining = list(errors)

    async def fn(state):
        if remaining:
            raise remaining.pop(0)
        return result

    return fn


def run(fn):
    return asyncio.run(run_agent_with_retry(fn, {}, "financial"))


def groq_429(message, retry_after=None):
    headers = {"retry-after": retry_after} if retry_after is not None else {}
    response = httpx.Response(
        429, headers=headers, request=httpx.Request("POST", "https://api.groq.com")
    )
    return groq.RateLimitError(message, response=response, body=None)


def limited_on(model, error=DAILY, result=None):
    """An agent that hits error while running on model, and answers otherwise."""
    calls = []

    async def fn(state):
        calls.append(current_model())
        if current_model() == model:
            raise RuntimeError(error)
        return dict(result or {"score": 70.0, "model": current_model()})

    fn.calls = calls
    return fn


# ── Per-minute limits: wait as long as Groq says ─────────────────────────────


def test_retry_waits_exactly_what_groq_says_plus_buffer(sleeps):
    fn = flaky(RuntimeError("429 rate_limit_exceeded. Please try again in 1.35s"))
    assert run(fn) == "ok"
    assert sleeps == [pytest.approx(2.85)]


def test_retry_after_header_is_preferred(sleeps):
    assert (
        run(flaky(groq_429("rate limited, try again in 40s", retry_after="7"))) == "ok"
    )
    assert sleeps == [pytest.approx(8.5)]


def test_retry_falls_back_to_exponential_backoff(sleeps):
    run(flaky(*[RuntimeError("429")] * 3))
    assert sleeps == [3, 6, 12]


def test_wait_with_buffer_is_capped_at_60s(sleeps):
    run(flaky(RuntimeError("429 try again in 59.5s")))
    assert sleeps == [60]


def test_retry_gives_up_after_max_retries(sleeps):
    with pytest.raises(RuntimeError):
        run(flaky(*[RuntimeError("429")] * 4))
    assert len(sleeps) == 3


@pytest.mark.parametrize(
    "error", [ValueError("bad output"), RuntimeError("500 server error")]
)
def test_other_errors_are_not_retried(sleeps, error):
    with pytest.raises(type(error)):
        run(flaky(error))
    assert sleeps == []


def test_status_code_429_counts_without_the_text(sleeps):
    assert run(flaky(groq_429("slow down"))) == "ok"
    assert len(sleeps) == 1


# ── Reading the wait ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "message, seconds",
    [
        ("Please try again in 1.35s.", 1.35),
        ("Please try again in 2m59.04s.", 179.04),
        ("Please try again in 1h2m3s", 3723),
        ("Please try again in 450ms", 0.45),
        ("Please try again in 7m", 420),
        ("Error code: 429", None),
        ("Please try again in a moment", None),
    ],
)
def test_rate_limit_wait_reads_groqs_message(message, seconds):
    wait = rate_limit_wait(RuntimeError(message))
    assert wait == (pytest.approx(seconds) if seconds is not None else None)


@pytest.mark.parametrize("header", ["soon", ""])
def test_unreadable_retry_after_header_falls_back_to_the_message(header):
    assert rate_limit_wait(groq_429("try again in 3s", retry_after=header)) == 3


@pytest.mark.parametrize(
    "message, wait, daily",
    [
        (DAILY, 572.4, True),
        ("Limit 1000, Used 1000 on requests per day (RPD)", None, True),
        ("on tokens per minute (TPM): Limit 8000", 4.0, False),
        ("on tokens per minute (TPM): Limit 8000", 60.0, False),
        ("on tokens per minute (TPM): Limit 8000", 60.5, True),  # too long to wait out
    ],
)
def test_daily_limit_detection(message, wait, daily):
    assert is_daily_limit(RuntimeError(message), wait) is daily


# ── Daily limits: fall back, never wait ──────────────────────────────────────


def test_daily_limit_runs_the_agent_on_the_fallback_model(sleeps):
    fn = limited_on("openai/gpt-oss-120b")
    result = run(fn)
    assert result == {"score": 70.0, "model": "openai/gpt-oss-20b", "fallback": True}
    assert fn.calls == ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]
    assert sleeps == []
    assert current_model() == "openai/gpt-oss-120b"  # the override ends with the agent


def test_a_long_per_minute_wait_also_falls_back(sleeps):
    fn = limited_on(
        "openai/gpt-oss-120b", error="429 tokens per minute. try again in 5m"
    )
    assert run(fn)["fallback"] is True
    assert sleeps == []


def test_fallback_model_waits_out_its_own_per_minute_limit(sleeps):
    errors = [RuntimeError("429 try again in 2s")]

    async def fn(state):
        if current_model() == "openai/gpt-oss-120b":
            raise RuntimeError(DAILY)
        if errors:
            raise errors.pop()
        return {"score": 60.0}

    assert run(fn) == {"score": 60.0, "fallback": True}
    assert sleeps == [pytest.approx(3.5)]


def test_no_fallback_model_fails_with_a_clear_message(sleeps, monkeypatch):
    monkeypatch.setattr(settings, "agent_fallback_model", None)
    with pytest.raises(ModelQuotaExhausted) as raised:
        run(limited_on("openai/gpt-oss-120b"))
    assert str(raised.value) == (
        "The AI model's usage limit (openai/gpt-oss-120b) is used up; "
        "it resets in about 10 minutes."
    )


def test_fallback_limited_too_fails_with_a_clear_message(sleeps):
    async def fn(state):
        raise RuntimeError("429 Limit 1000 on requests per day (RPD)")

    with pytest.raises(
        ModelQuotaExhausted,
        match=r"\(openai/gpt-oss-20b\) is used up; "
        r"it resets later today",
    ):
        run(fn)


@pytest.mark.parametrize(
    "wait, when",
    [
        (75, "in about a minute"),
        (1500, "in about 25 minutes"),
        (5 * 3600 + 100, "in about 5 hours"),
    ],
)
def test_reset_time_wording(sleeps, monkeypatch, wait, when):
    monkeypatch.setattr(settings, "agent_fallback_model", None)
    with pytest.raises(ModelQuotaExhausted, match=f"resets {when}.$"):
        run(flaky(groq_429("per day", retry_after=str(wait))))
