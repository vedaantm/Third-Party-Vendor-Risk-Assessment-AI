# backend/app/agents/retry.py

"""
Running a specialist agent through the model provider's rate limits
(ADR 0019).

Groq limits each model per minute (requests, tokens) and per day. A
per-minute limit clears in seconds: the agent waits as long as Groq says
and tries again. A per-day limit does not clear within an evaluation, so
waiting is pointless: the agent is run once more on the fallback model
(AGENT_FALLBACK_MODELS), and its result is marked "fallback" — the
meta-agent never makes an automated decision on such an evaluation.
AGENT_FALLBACK_MODELS is a chain: each limited model hands over to the
next one not known to be out of requests (llm/capacity.py, ADR 0021).
When none is left, the agent fails with ModelQuotaExhausted, whose
message says what happened.
"""

import asyncio
import re
from collections.abc import Awaitable, Callable
from typing import Any

from app.llm import capacity
from app.llm.config import PRIMARY_MODEL, current_model, using_model
from app.log import get_logger
from app.settings import settings

log = get_logger(__name__)

# A wait longer than this is treated like a daily limit: fall back or fail
MAX_WAIT_SECONDS = 60
# Added to the wait Groq asks for, so the retry lands after the window
WAIT_BUFFER_SECONDS = 1.5

_DAILY = re.compile(r"per day|\((?:TPD|RPD)\)", re.IGNORECASE)
# "try again in 1.35s", "2m59.04s", "1h2m3s", "450ms"
_TRY_AGAIN = re.compile(
    r"try again in\s+(?:(?P<h>\d+)h)?(?:(?P<m>\d+)m(?!s))?"
    r"(?:(?P<s>\d+(?:\.\d+)?)s|(?P<ms>\d+(?:\.\d+)?)ms)?",
    re.IGNORECASE,
)


class ModelQuotaExhausted(RuntimeError):
    """The model's usage limit is reached and will not clear soon."""


def is_rate_limit(error: Exception) -> bool:
    if getattr(error, "status_code", None) == 429:
        return True
    text = str(error)
    return "429" in text or "rate_limit_exceeded" in text


def rate_limit_wait(error: Exception) -> float | None:
    """Seconds until the limit clears, as Groq reports it, if it does."""
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", None) or {}
    try:
        return float(headers["retry-after"])
    except (KeyError, TypeError, ValueError):
        pass
    match = _TRY_AGAIN.search(str(error))
    if not match or not any(match.groupdict().values()):
        return None
    parts = {k: float(v) for k, v in match.groupdict().items() if v}
    return (
        parts.get("h", 0) * 3600
        + parts.get("m", 0) * 60
        + parts.get("s", 0)
        + parts.get("ms", 0) / 1000
    )


def is_daily_limit(error: Exception, wait: float | None) -> bool:
    return bool(_DAILY.search(str(error))) or (
        wait is not None and wait > MAX_WAIT_SECONDS
    )


def _when(wait: float | None) -> str:
    if wait is None:
        return "later today"
    if wait < 90:
        return "in about a minute"
    if wait < 3600:
        return f"in about {round(wait / 60)} minutes"
    return f"in about {round(wait / 3600)} hours"


async def run_agent_with_retry(
    fn: Callable[[Any], Awaitable[dict]],
    state: dict,
    name: str,
    max_retries: int = 3,
    sleep: Callable[[float], Awaitable[None]] | None = None,
) -> dict:
    """Run fn(state), waiting out per-minute limits and falling back on daily ones."""
    sleep = sleep or asyncio.sleep
    for attempt in range(max_retries + 1):
        try:
            return await fn(state)
        except Exception as e:
            if not is_rate_limit(e):
                raise
            wait = rate_limit_wait(e)
            if is_daily_limit(e, wait):
                return await _on_fallback(fn, state, name, max_retries, sleep, wait)
            if attempt == max_retries:
                raise
            # Groq's own figure gets a buffer; without one, back off 3, 6, 12s
            delay = (
                min(wait + WAIT_BUFFER_SECONDS, MAX_WAIT_SECONDS)
                if wait is not None
                else 3 * 2**attempt
            )
            log.warning(
                "agent.rate_limited",
                agent=name,
                wait_s=round(delay, 1),
                attempt=attempt + 1,
                max_attempts=max_retries,
            )
            await sleep(delay)
    raise AssertionError("unreachable")  # pragma: no cover


def agent_chain() -> tuple[str, ...]:
    return tuple(dict.fromkeys((PRIMARY_MODEL, *settings.agent_fallback_chain)))


# An agent makes two requests (analysis, scoring); a fallback model with
# fewer known to be left would only fail again
REQUESTS_PER_AGENT = 2


async def _next_model(model: str) -> str | None:
    """The first model after model in the chain not known to be out of requests."""
    chain = agent_chain()
    later = chain[chain.index(model) + 1 :] if model in chain else chain[1:]
    for candidate in later:
        left = await capacity.available(candidate)
        if left is None or left >= REQUESTS_PER_AGENT:
            return candidate
        log.info("agent.fallback_skipped", model=candidate, left=round(left, 1))
    return None


async def _on_fallback(fn, state, name, max_retries, sleep, wait) -> dict:
    model = current_model()
    fallback = await _next_model(model)
    if fallback is None:
        log.warning("agent.quota_exhausted", agent=name, model=model)
        raise ModelQuotaExhausted(
            f"The AI model's usage limit ({model}) is used up; it resets {_when(wait)}."
        )
    log.warning("agent.fallback_model", agent=name, model=model, fallback=fallback)
    with using_model(fallback):
        result = await run_agent_with_retry(fn, state, name, max_retries, sleep)
    return {**result, "fallback": True}
