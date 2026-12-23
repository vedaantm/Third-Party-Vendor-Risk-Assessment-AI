# backend/app/llm/config.py — Groq chat models (was app/config_watsonx.py)

import asyncio
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal

import httpx
from langchain_groq import ChatGroq

from app.llm import capacity
from app.services.limits import usage_meter
from app.settings import settings

# PRIMARY_MODEL = "llama-3.3-70b-versatile"   # same model, same capability
PRIMARY_MODEL = "openai/gpt-oss-120b"

ReasoningEffort = Literal["low", "medium", "high"]


@dataclass(frozen=True)
class ModelProfile:
    """What a model accepts, so one get_llm call works on every model in a chain."""

    max_output_tokens: int | None = None    # a request asking for more is rejected
    # Our effort -> the model's value; None: the model takes no effort setting
    efforts: dict[str, str] | None = None


_GPT_OSS = ModelProfile(efforts={"low": "low", "medium": "medium", "high": "high"})
MODEL_PROFILES: dict[str, ModelProfile] = {
    "openai/gpt-oss-120b": _GPT_OSS,
    "openai/gpt-oss-20b": _GPT_OSS,
    # 1,000 output tokens a minute on this account: a larger max_tokens is
    # refused outright (measured). Thinking is on ("default") or off ("none").
    "qwen/qwen3.8-27b": ModelProfile(
        max_output_tokens=1000,
        efforts={"low": "none", "medium": "default", "high": "default"},
    ),
}


def profile(model_id: str) -> ModelProfile:
    return MODEL_PROFILES.get(model_id, ModelProfile())


def output_budget(model_id: str, wanted: int) -> int:
    cap = profile(model_id).max_output_tokens
    return min(wanted, cap) if cap else wanted


def effort_for(model_id: str, effort: str | None) -> str | None:
    efforts = profile(model_id).efforts
    return efforts.get(effort) if (efforts and effort) else None


# One HTTP client per event loop for every model call, carrying the hook
# that records each response's rate-limit headers (llm/capacity.py)
_clients: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient]" = (
    weakref.WeakKeyDictionary()
)


def _http_client() -> httpx.AsyncClient | None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None   # no loop yet: ChatGroq's own client, unrecorded
    client = _clients.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(60.0, connect=10.0),
            event_hooks={"response": [capacity.on_response]},
        )
        _clients[loop] = client
    return client

# The model an agent uses when none is named. using_model() changes it for
# one task, so an agent retried on the fallback model (ADR 0019) builds its
# LLMs on that model without every agent taking a model argument.
_model: ContextVar[str | None] = ContextVar("vendoriq_model", default=None)


def current_model() -> str:
    return _model.get() or PRIMARY_MODEL


@contextmanager
def using_model(model_id: str) -> Iterator[None]:
    token = _model.set(model_id)
    try:
        yield
    finally:
        _model.reset(token)


def get_llm(
    model_id:    str | None = None,
    temperature: float = 0.0,
    max_tokens:  int   = 1000,
    reasoning_effort: ReasoningEffort | None = None,
) -> ChatGroq:
    """
    A Groq chat model. gpt-oss models reason before they answer, and that
    hidden reasoning counts toward max_tokens: reasoning_effort="low" keeps
    it short for calls that only need to produce a formatted answer. Both
    are translated per model (MODEL_PROFILES), so a fallback model in a
    chain gets values it accepts.
    """
    model = model_id or current_model()
    return ChatGroq(
        model=model,
        api_key=settings.groq_api_key,
        temperature=temperature,
        max_tokens=output_budget(model, max_tokens),
        # Counts tokens against the org's daily budget (ADR 0017)
        callbacks=[usage_meter],
        reasoning_effort=effort_for(model, reasoning_effort),   # None: the model's default
        http_async_client=_http_client(),
    )
