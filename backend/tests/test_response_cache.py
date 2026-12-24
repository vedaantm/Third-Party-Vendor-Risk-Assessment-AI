"""
The eval response cache (ADR 0026), through the real ChatGroq request and
response code: only Groq's HTTP endpoint is replaced, by FakeGroq.
"""

import asyncio
import json
import re
from pathlib import Path

import groq
import httpx
import pytest
from groq.types.chat import ChatCompletion
from langchain_core.messages import HumanMessage, SystemMessage

from app.agents.base_agent import validate_agent_output
from app.agents.structured_output import (
    AgentOutput,
    _failed_generation,
    run_scoring_call,
)
from app.llm import response_cache
from app.llm.config import get_llm
from app.llm.response_cache import (
    CachedModelError,
    ResponseCache,
    ResponseCacheMiss,
    caching,
    key_of,
)
from app.services import limits

SECRET = "gsk_test_never_written_anywhere_0123456789"
BACKEND = Path(__file__).resolve().parent.parent

SCORE = {
    "score": 81.0,
    "explanation": "Stable.",
    "evidence": ["current_ratio 1.8 [Yahoo Finance]"],
    "confidence": 0.9,
    "red_flags": [],
}


def completion(content: str, tokens: int = 120, finish: str = "stop") -> ChatCompletion:
    return ChatCompletion.model_validate(
        {
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "created": 1766600000,
            "model": "openai/gpt-oss-120b",
            "system_fingerprint": "fp_1",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": finish,
                    "message": {"role": "assistant", "content": content},
                }
            ],
            "usage": {
                "prompt_tokens": tokens - 20,
                "completion_tokens": 20,
                "total_tokens": tokens,
            },
        }
    )


def bad_request(body: dict) -> groq.BadRequestError:
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    return groq.BadRequestError(
        "Error code: 400", response=httpx.Response(400, request=request), body=body
    )


def rate_limited() -> groq.RateLimitError:
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    return groq.RateLimitError(
        "Error code: 429", response=httpx.Response(429, request=request), body={}
    )


class FakeGroq:
    """Stands in for AsyncGroq().chat.completions: records each request, plays a script."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests: list[dict] = []

    async def create(self, **request):
        self.requests.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


def llm(fake: FakeGroq, **options):
    model = get_llm(**{"model_id": "openai/gpt-oss-120b", **options})
    model.groq_api_key = groq_secret()
    model.async_client = fake
    return model


def groq_secret():
    from pydantic import SecretStr

    return SecretStr(SECRET)


def ask(model, text: str = "Assess Okta.", system: str = "You are an analyst."):
    return asyncio.run(
        model.ainvoke([SystemMessage(content=system), HumanMessage(content=text)])
    )


def stored(root: Path) -> list[dict]:
    return [json.loads(p.read_text()) for p in sorted(root.glob("*/*.json"))]


# ─── Off by default ───────────────────────────────────────────────────────────


def test_without_a_cache_every_call_goes_to_the_model(tmp_path):
    fake = FakeGroq(completion("one"))
    model = llm(fake)
    assert response_cache.active() is None
    assert ask(model).content == "one"
    assert ask(model).content == "one"
    assert len(fake.requests) == 2
    assert not list(tmp_path.iterdir())


def test_nothing_in_the_app_turns_the_cache_on():
    """Only the eval harness may: the API's prompts carry clients' data."""
    users = [
        str(p.relative_to(BACKEND))
        for p in (BACKEND / "app").rglob("*.py")
        if re.search(r"\bcaching\(", p.read_text(encoding="utf-8"))
        and p.name != "response_cache.py"
    ]
    assert users == []
    assert "caching(" in (BACKEND / "tests/eval/harness.py").read_text(encoding="utf-8")


# ─── use ──────────────────────────────────────────────────────────────────────


def test_a_repeated_request_is_answered_from_the_cache(tmp_path):
    fake = FakeGroq(completion("first answer"), completion("a different answer"))
    with caching(ResponseCache(tmp_path)) as cache:
        first = ask(llm(fake))
    assert cache.stats.as_dict() == {
        "hits": 0,
        "live": 1,
        "refused": 0,
        "unreadable": 0,
        "live_by_model": {"openai/gpt-oss-120b": 1},
    }
    # A new run, a new process's worth of objects: only the files carry over
    with caching(ResponseCache(tmp_path)) as cache:
        again = ask(llm(fake))
    assert len(fake.requests) == 1
    assert cache.stats.hits == 1 and cache.stats.live == 0
    assert again.content == first.content == "first answer"
    assert again.response_metadata["finish_reason"] == "stop"
    assert again.usage_metadata == first.usage_metadata


def test_the_key_is_the_request_as_sent(tmp_path):
    fake = FakeGroq(completion("x"))
    with caching(ResponseCache(tmp_path)):
        ask(llm(fake))
    [entry] = stored(tmp_path)
    sent = fake.requests[0]
    assert entry["request"] == json.loads(
        json.dumps({"messages": sent.pop("messages"), "params": sent})
    )
    [path] = list(tmp_path.glob("*/*.json"))
    assert path.stem == key_of(entry["request"]) and path.parent.name == path.stem[:2]
    assert entry["model"] == "openai/gpt-oss-120b"


@pytest.mark.parametrize(
    "change",
    [
        {"text": "Assess Okta, Inc."},  # the input
        {"system": "You are a strict analyst."},  # the prompt
        {"model_id": "openai/gpt-oss-20b"},
        {"max_tokens": 2000},
        {"temperature": 0.5},
        {"reasoning_effort": "low"},
    ],
)
def test_any_change_to_the_request_is_a_new_entry(tmp_path, change):
    options = {k: v for k, v in change.items() if k not in ("text", "system")}
    words = {k: v for k, v in change.items() if k in ("text", "system")}
    fake = FakeGroq(completion("x"))
    with caching(ResponseCache(tmp_path)) as cache:
        ask(llm(fake))
        ask(llm(fake, **options), **words)
    assert cache.stats.live == 2 and cache.stats.hits == 0
    assert len(stored(tmp_path)) == 2


def test_keys_do_not_depend_on_dict_order():
    assert key_of({"a": 1, "b": {"c": 2, "d": 3}}) == key_of(
        {"b": {"d": 3, "c": 2}, "a": 1}
    )


def test_a_request_that_is_not_plain_json_is_refused():
    with pytest.raises(TypeError):
        key_of({"client": object()})


def test_no_secret_reaches_an_entry(tmp_path):
    with caching(ResponseCache(tmp_path)):
        ask(llm(FakeGroq(completion("x"))))
    text = "".join(p.read_text() for p in tmp_path.rglob("*.json"))
    assert SECRET not in text
    assert "api_key" not in text


# ─── Structured output and errors ─────────────────────────────────────────────


def test_a_structured_scoring_call_replays_to_the_same_output(tmp_path):
    fake = FakeGroq(completion(json.dumps(SCORE)))
    messages = [SystemMessage(content="Score it."), HumanMessage(content="Okta data")]

    def score(cache_root):
        with caching(ResponseCache(cache_root)) as cache:
            out = asyncio.run(
                run_scoring_call(
                    llm(fake), messages, parse=json.loads, agent="financial"
                )
            )
        return out, cache

    live, first = score(tmp_path)
    replayed, second = score(tmp_path)
    assert replayed == live == validate_agent_output(AgentOutput(**SCORE).model_dump())
    assert (first.stats.live, second.stats.hits, len(fake.requests)) == (1, 1, 1)
    # The JSON schema is part of the request, so it is part of the key
    [entry] = stored(tmp_path)
    assert entry["request"]["params"]["response_format"]["type"] == "json_schema"


def test_output_outside_the_schema_is_stored_and_raised_again(tmp_path):
    body = {
        "error": {
            "code": "json_validate_failed",
            "message": "bad",
            "failed_generation": '{"score": 8',
        }
    }
    fake = FakeGroq(bad_request(body))
    for _ in range(2):
        with (
            caching(ResponseCache(tmp_path)),
            pytest.raises((groq.BadRequestError, CachedModelError)) as raised,
        ):
            ask(llm(fake))
    assert isinstance(raised.value, CachedModelError)
    assert raised.value.status_code == 400
    # The agents read the partial output from it exactly as from Groq's error
    assert _failed_generation(raised.value) == '{"score": 8'
    assert len(fake.requests) == 1


@pytest.mark.parametrize(
    "error",
    [
        rate_limited(),
        bad_request({"error": {"code": "context_length_exceeded"}}),
        bad_request({"error": {"message": "Please reduce the length of the messages"}}),
    ],
)
def test_errors_that_say_nothing_about_the_answer_are_not_stored(tmp_path, error):
    fake = FakeGroq(error)
    with caching(ResponseCache(tmp_path)) as cache:
        for _ in range(2):
            with pytest.raises(groq.APIStatusError):
                ask(llm(fake))
    assert len(fake.requests) == 2
    assert cache.stats.live == 0 and not stored(tmp_path)


# ─── only and refresh ─────────────────────────────────────────────────────────


def test_only_mode_refuses_a_miss_without_calling_the_model(tmp_path):
    fake = FakeGroq(completion("x"))
    with (
        caching(ResponseCache(tmp_path, "only")) as cache,
        pytest.raises(ResponseCacheMiss),
    ):
        ask(llm(fake))
    assert fake.requests == [] and cache.stats.refused == 1 and not stored(tmp_path)


def test_only_mode_replays_a_hit(tmp_path):
    fake = FakeGroq(completion("stored"))
    with caching(ResponseCache(tmp_path)):
        ask(llm(fake))
    with caching(ResponseCache(tmp_path, "only")) as cache:
        assert ask(llm(fake)).content == "stored"
    assert cache.stats.hits == 1 and len(fake.requests) == 1


def test_refresh_mode_asks_again_and_replaces_the_answer(tmp_path):
    fake = FakeGroq(completion("old"), completion("new"))
    with caching(ResponseCache(tmp_path)):
        ask(llm(fake))
    with caching(ResponseCache(tmp_path, "refresh")) as cache:
        assert ask(llm(fake)).content == "new"
    assert cache.stats.live == 1 and cache.stats.hits == 0
    [entry] = stored(tmp_path)
    assert entry["response"]["choices"][0]["message"]["content"] == "new"


def test_an_unknown_mode_is_refused(tmp_path):
    with pytest.raises(ValueError, match="unknown cache mode"):
        ResponseCache(tmp_path, "sometimes")  # type: ignore[arg-type]


# ─── Damaged entries ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "damage",
    [
        lambda e: "{not json",
        lambda e: json.dumps({**e, "request": {**e["request"], "messages": []}}),
        lambda e: json.dumps({**e, "format": 0}),
        lambda e: json.dumps({**e, "response": None}),
    ],
)
def test_a_damaged_entry_never_answers(tmp_path, damage):
    fake = FakeGroq(completion("first"), completion("second"))
    with caching(ResponseCache(tmp_path)):
        ask(llm(fake))
    [path] = list(tmp_path.glob("*/*.json"))
    path.write_text(damage(json.loads(path.read_text())))
    with caching(ResponseCache(tmp_path)) as cache:
        assert ask(llm(fake)).content == "second"
    assert cache.stats.unreadable == 1 and cache.stats.live == 1


def test_an_entry_is_written_whole_or_not_at_all(tmp_path, monkeypatch):
    def fail(*_):
        raise OSError("disk full")

    monkeypatch.setattr(response_cache.os, "replace", fail)
    with caching(ResponseCache(tmp_path)), pytest.raises(OSError):
        ask(llm(FakeGroq(completion("x"))))
    assert list(tmp_path.rglob("*.json")) == []


# ─── Tokens, pruning ──────────────────────────────────────────────────────────


def test_a_hit_spends_no_tokens(tmp_path):
    fake = FakeGroq(completion("x", tokens=500))

    def tokens_used():
        meter = limits._Meter()
        reset = limits._meter.set(meter)
        try:
            ask(llm(fake))
        finally:
            limits._meter.reset(reset)
        return meter.tokens

    with caching(ResponseCache(tmp_path)):
        assert tokens_used() == 500
        assert tokens_used() == 0


def test_prune_keeps_only_what_the_run_used(tmp_path):
    fake = FakeGroq(completion("x"))
    with caching(ResponseCache(tmp_path)):
        ask(llm(fake), text="kept")
        ask(llm(fake), text="stale")
    with caching(ResponseCache(tmp_path)) as cache:
        ask(llm(fake), text="kept")
    removed = cache.prune()
    assert len(removed) == 1
    [entry] = stored(tmp_path)
    assert entry["request"]["messages"][1]["content"] == "kept"
    assert all(any(d.iterdir()) for d in tmp_path.iterdir())
