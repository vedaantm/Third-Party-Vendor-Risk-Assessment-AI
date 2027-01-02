# backend/app/llm/config.py — Groq chat models (was app/config_watsonx.py)

import asyncio
import json
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Literal

import groq
import httpx
from langchain_core.callbacks import AsyncCallbackManagerForLLMRun
from langchain_core.messages import BaseMessage
from langchain_core.outputs import ChatResult
from langchain_groq import ChatGroq
from langchain_groq.chat_models import _handle_groq_invalid_request

from app.llm import capacity, gateway, ratelimit, response_cache
from app.services.limits import usage_meter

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
            event_hooks={
                "request": [gateway.rewrite],
                "response": [capacity.on_response, gateway.on_response],
            },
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


class CachingChatGroq(ChatGroq):
    """
    ChatGroq that answers from the eval response cache when one is active
    (llm/response_cache.py, ADR 0026), and is ChatGroq unchanged otherwise.

    The cached path repeats ChatGroq._agenerate's three steps (build the
    request, send it, convert the response) so the key is the request
    exactly as sent and a hit is converted by the same code as a live
    answer. tests/test_response_cache.py runs this path against the
    installed langchain-groq, so an upgrade that changes those steps fails
    there rather than in an eval.
    """

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        cache = response_cache.active()
        if cache is None or self.streaming:
            message_dicts, params = self._create_message_dicts(messages, stop)
            await self._wait_for_tokens(message_dicts, {**params, **kwargs})
            try:
                return await super()._agenerate(
                    messages, stop=stop, run_manager=run_manager, **kwargs
                )
            except groq.APIStatusError as e:
                raise await self._provider_error(e) from None

        message_dicts, params = self._create_message_dicts(messages, stop)
        params = self._filter_gateway_headers({**params, **kwargs})
        # Through JSON once: what is keyed is exactly what is stored and compared
        request = json.loads(
            response_cache.canonical({"messages": message_dicts, "params": params})
        )
        key = response_cache.key_of(request)

        entry = cache.lookup(key, request)
        if entry is not None:
            if entry.response is None:  # lookup() returns exactly one of the two
                error = entry.error or {}
                raise response_cache.CachedModelError(
                    error.get("message", "json_validate_failed"),
                    status_code=error.get("status_code", 400),
                    body=error.get("body"),
                )
            result = self._create_chat_result(entry.response, params)
            for generation in result.generations:
                # The token meter skips these: a hit spends nothing (limits.py)
                generation.generation_info = {
                    **(generation.generation_info or {}),
                    response_cache.HIT: True,
                }
            return result
        if cache.mode == "only":
            raise cache.refuse(key, request)

        await self._wait_for_tokens(message_dicts, params)
        try:
            response = await self.async_client.create(messages=message_dicts, **params)
        except groq.BadRequestError as e:
            e = gateway.unwrap(e)
            if response_cache.is_output_error(e.status_code, e.body):
                cache.store(key, request, error={
                    "status_code": e.status_code, "message": str(e), "body": e.body})
            _handle_groq_invalid_request(e)
        except groq.APIStatusError as e:
            raise await self._provider_error(e) from None
        stored = response.model_dump(mode="json") if hasattr(response, "model_dump") else response
        cache.store(key, request, response=stored)
        return self._create_chat_result(stored, params)


    async def _wait_for_tokens(self, message_dicts: list, params: dict) -> None:
        """Before a live request: the provider's and the org's tokens (llm/ratelimit.py)."""
        body = {"messages": message_dicts, **params}
        await ratelimit.acquire(self.model_name, ratelimit.estimate_tokens(body))

    async def _provider_error(self, error: groq.APIStatusError) -> groq.APIStatusError:
        """
        The provider's error as the Groq client would have raised it (the
        gateway's wrapping removed). After a 429 every worker holds off the
        model for the Retry-After the provider gave.
        """
        error = gateway.unwrap(error)
        if error.status_code == 429:
            headers = error.response.headers if error.response is not None else {}
            try:
                wait = float(ratelimit.header(headers, "retry-after") or 0)
            except ValueError:
                wait = 0.0
            await ratelimit.block(self.model_name, wait)
        return error


def get_llm(
    model_id:    str | None = None,
    temperature: float = 0.0,
    max_tokens:  int   = 1000,
    reasoning_effort: ReasoningEffort | None = None,
) -> CachingChatGroq:
    """
    A Groq chat model (CachingChatGroq: plain ChatGroq unless an eval
    response cache is active). gpt-oss models reason before they answer, and that
    hidden reasoning counts toward max_tokens: reasoning_effort="low" keeps
    it short for calls that only need to produce a formatted answer. Both
    are translated per model (MODEL_PROFILES), so a fallback model in a
    chain gets values it accepts.
    """
    model = model_id or current_model()
    return CachingChatGroq(
        model=model,
        # Through the LLM gateway when one is configured, never around it (ADR 0049)
        api_key=gateway.api_key(),
        base_url=gateway.base_url(),
        temperature=temperature,
        max_tokens=output_budget(model, max_tokens),
        # Counts tokens against the org's daily budget (ADR 0017)
        callbacks=[usage_meter],
        reasoning_effort=effort_for(model, reasoning_effort),   # None: the model's default
        http_async_client=_http_client(),
    )
