"""get_llm, reasoning effort and the per-task model (app/llm/config.py, ADR 0019)."""

import asyncio

import pytest

from app.llm.config import PRIMARY_MODEL, current_model, get_llm, using_model
from app.services.limits import usage_meter


def test_defaults():
    llm = get_llm()
    assert (llm.model_name, llm.max_tokens) == (PRIMARY_MODEL, 1000)
    assert llm.temperature < 1e-6  # ChatGroq stores 0 as 1e-8
    assert llm.reasoning_effort is None  # the model's own default
    assert llm.callbacks == [usage_meter]


def test_reasoning_effort_is_passed_through():
    assert get_llm(reasoning_effort="low").reasoning_effort == "low"


def test_named_model_wins_over_the_task_model():
    with using_model("openai/gpt-oss-20b"):
        assert get_llm().model_name == "openai/gpt-oss-20b"
        assert (
            get_llm(model_id="llama-3.1-8b-instant").model_name
            == "llama-3.1-8b-instant"
        )
    assert get_llm().model_name == PRIMARY_MODEL


def test_using_model_is_restored_after_an_error():
    try:
        with using_model("openai/gpt-oss-20b"):
            raise RuntimeError
    except RuntimeError:
        pass
    assert current_model() == PRIMARY_MODEL


def test_using_model_does_not_leak_into_concurrent_tasks():
    seen = {}

    async def fallback_task(started, release):
        with using_model("openai/gpt-oss-20b"):
            started.set()
            await release.wait()
            seen["fallback"] = current_model()

    async def other_task(started, release):
        await started.wait()
        seen["other"] = current_model()
        release.set()

    async def main():
        started, release = asyncio.Event(), asyncio.Event()
        await asyncio.gather(
            fallback_task(started, release), other_task(started, release)
        )

    asyncio.run(main())
    assert seen == {"fallback": "openai/gpt-oss-20b", "other": PRIMARY_MODEL}


# ── Model profiles (ADR 0021) ─────────────────────────────


def test_a_capped_model_never_gets_more_than_it_accepts():
    """qwen on this account refuses max_tokens over 1,000 outright (measured)."""
    assert get_llm(model_id="qwen/qwen3.8-27b", max_tokens=4000).max_tokens == 1000
    assert get_llm(model_id="qwen/qwen3.8-27b", max_tokens=600).max_tokens == 600
    assert get_llm(model_id="openai/gpt-oss-20b", max_tokens=4000).max_tokens == 4000


def test_more_room_on_a_capped_model_stays_within_its_cap():
    from app.agents.structured_output import with_more_room

    roomier = with_more_room(get_llm(model_id="qwen/qwen3.8-27b", max_tokens=800))
    assert (roomier.max_tokens, roomier.reasoning_effort) == (1000, "none")


@pytest.mark.parametrize(
    "model, effort, sent",
    [
        ("openai/gpt-oss-120b", "medium", "medium"),
        ("qwen/qwen3.8-27b", "low", "none"),  # qwen takes only none / default
        ("qwen/qwen3.8-27b", "medium", "default"),
        ("qwen/qwen3.8-27b", None, None),
        ("some/unlisted-model", "low", None),  # unknown: the model's own default
    ],
)
def test_reasoning_effort_is_translated_per_model(model, effort, sent):
    assert get_llm(model_id=model, reasoning_effort=effort).reasoning_effort == sent


def test_outside_an_event_loop_no_shared_client_is_attached():
    assert get_llm().http_async_client is None
