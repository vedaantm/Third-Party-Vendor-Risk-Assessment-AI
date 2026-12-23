"""get_llm, reasoning effort and the per-task model (app/llm/config.py, ADR 0019)."""

import asyncio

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
