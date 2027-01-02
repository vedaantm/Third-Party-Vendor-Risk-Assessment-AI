# backend/app/llm/gateway.py

"""
Model requests through the LLM gateway, the LiteLLM proxy (ADR 0049).

With LLM_GATEWAY_URL set, the app never calls a provider itself: the
gateway holds the Groq key, answers repeated requests from its Redis
cache, enforces this key's budget, and falls back to a local Ollama model
("local", the last model of the app's fallback chains; the gateway
itself never switches models, see infra/litellm/config.yaml).

The app keeps its Groq client (ChatGroq): the request body it sends is
exactly what it sent to Groq, so every recorded eval answer (keyed on that
body, llm/response_cache.py) stays valid. Three things differ and are
handled here:

  - path: the Groq client posts to /openai/v1/chat/completions; the
    gateway serves /v1/chat/completions. rewrite() fixes the path.
  - errors: the gateway wraps the provider's error in its own body.
    unwrap() puts Groq's body back, so a json_validate_failed 400 is
    still recognised (agents/structured_output.py).
  - who answered: should the gateway ever be configured to fall back, a
    fallback is another model's answer. served() collects, for the calls
    made inside it, the models the gateway says answered after one, so
    the agent's result is marked "fallback" and the meta-agent never
    decides automatically on it (ADR 0019).
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, TypeVar

import httpx
from pydantic import SecretStr

from app.log import get_logger
from app.settings import settings

log = get_logger(__name__)

E = TypeVar("E", bound=Exception)

GROQ_PATH = "/openai/v1/"
GATEWAY_PATH = "/v1/"
FALLBACKS_HEADER = "x-litellm-attempted-fallbacks"
MODEL_GROUP_HEADER = "x-litellm-model-group"
MODEL_ID_HEADER = "x-litellm-model-id"


def enabled() -> bool:
    return bool(settings.llm_gateway_url)


def base_url() -> str | None:
    return settings.llm_gateway_url.rstrip("/") if settings.llm_gateway_url else None


def api_key() -> SecretStr:
    """The gateway's key for this app when the gateway is on, else the Groq key."""
    if enabled():
        if settings.llm_gateway_key is None:
            raise RuntimeError(
                "LLM_GATEWAY_URL is set but LLM_GATEWAY_KEY is not: run make gateway-key"
            )
        return settings.llm_gateway_key
    return settings.groq_api_key


async def rewrite(request: httpx.Request) -> None:
    """httpx request hook: the Groq client's path, as the gateway serves it."""
    if not enabled():
        return
    path = request.url.path
    if GROQ_PATH in path:
        request.url = request.url.copy_with(
            path=path.replace(GROQ_PATH, GATEWAY_PATH, 1)
        )


def unwrap(error: E) -> E:
    """
    error with the provider's own body, when the gateway wrapped it.
    LiteLLM answers (measured, 1.116)
      {"error": {"message": "litellm.BadRequestError: GroqException - …",
                 "code": "400",
                 "provider_specific_fields": {"code": "json_validate_failed",
                                              "failed_generation": "…"}}}
    and Groq's body is {"error": {"message", "code", "failed_generation"}}.
    Anything else is left alone.
    """
    body = getattr(error, "body", None)
    detail = body.get("error", body) if isinstance(body, dict) else None
    fields = (
        detail.get("provider_specific_fields") if isinstance(detail, dict) else None
    )
    if (
        not isinstance(detail, dict)
        or not isinstance(fields, dict)
        or "code" not in fields
    ):
        return error
    message = str(detail.get("message") or "")
    inner = {
        "message": message.split(" - ", 1)[-1],
        "type": detail.get("type"),
        **fields,
    }
    try:
        error.body = {"error": inner}  # type: ignore[attr-defined]
    except AttributeError:
        pass
    return error


class Served:
    """The gateway's fallback answers seen inside one served() block."""

    def __init__(self) -> None:
        self.fallbacks: list[str] = []


_served: ContextVar[Served | None] = ContextVar("vendoriq_gateway_served", default=None)


@contextmanager
def served() -> Iterator[Served]:
    seen = Served()
    token = _served.set(seen)
    try:
        yield seen
    finally:
        _served.reset(token)


async def on_response(response: httpx.Response) -> None:
    """httpx response hook: note an answer the gateway got from a fallback model."""
    if not enabled() or "/chat/completions" not in response.request.url.path:
        return
    try:
        attempted = int(response.headers.get(FALLBACKS_HEADER) or 0)
    except ValueError:
        attempted = 0
    if attempted <= 0:
        return
    model = (
        response.headers.get(MODEL_GROUP_HEADER)
        or response.headers.get(MODEL_ID_HEADER)
        or "gateway fallback"
    )
    log.warning("gateway.fallback_answered", model=model, attempted=attempted)
    seen = _served.get()
    if seen is not None:
        seen.fallbacks.append(model)


def mark(result: dict[str, Any], seen: Served) -> dict[str, Any]:
    """result marked as a fallback answer if any of its calls was one."""
    if not seen.fallbacks:
        return result
    models = ",".join(dict.fromkeys(seen.fallbacks))
    return {**result, "fallback": True, "model": models}
