# backend/app/llm/config.py — Groq chat models (was app/config_watsonx.py)

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal

from langchain_groq import ChatGroq

from app.services.limits import usage_meter
from app.settings import settings

# PRIMARY_MODEL = "llama-3.3-70b-versatile"   # same model, same capability
PRIMARY_MODEL = "openai/gpt-oss-120b"

ReasoningEffort = Literal["low", "medium", "high"]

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
    it short for calls that only need to produce a formatted answer.
    """
    return ChatGroq(
        model=model_id or current_model(),
        api_key=settings.groq_api_key,
        temperature=temperature,
        max_tokens=max_tokens,
        # Counts tokens against the org's daily budget (ADR 0017)
        callbacks=[usage_meter],
        reasoning_effort=reasoning_effort,   # None: the model's default
    )
