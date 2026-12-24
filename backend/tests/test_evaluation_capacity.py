"""What an evaluation needs from the model provider (app/services/evaluation_capacity.py, ADR 0021)."""

import pytest

from app.llm.capacity import Hold, Plan
from app.services import evaluation_capacity


def test_needs_follow_the_configured_chains(monkeypatch):
    from app.settings import settings

    monkeypatch.setattr(settings, "agent_fallback_models", "openai/gpt-oss-20b")
    monkeypatch.setattr(settings, "cert_judge_fallback_models", "qwen/qwen3.8-27b")
    agents, judge = evaluation_capacity.needs()
    assert (agents.chain, agents.requests, agents.unit) == (
        ("openai/gpt-oss-120b", "openai/gpt-oss-20b"),
        10,
        2,
    )
    assert (judge.chain, judge.requests, judge.unit) == (
        ("openai/gpt-oss-20b", "qwen/qwen3.8-27b"),
        3,  # web pages, search results when they prove too little, SEC filing
        1,
    )


@pytest.mark.parametrize(
    "seconds, wait",
    [
        (1, "about 1 minute."),
        (864, "about 15 minutes."),
        (5340, "about 89 minutes."),
        (5400, "about 2 hours."),
        (86400, "about 24 hours."),
    ],
)
def test_refusal_says_what_and_when(seconds, wait):
    text = evaluation_capacity.refusal(
        Plan(Hold("e", {}), ["analysis agents"], seconds)
    )
    assert "(analysis agents)" in text and text.endswith(wait)
