"""What a user is told when a model call fails (app/llm/errors.py, ADR 0019)."""

import groq
import httpx
import pytest

from app.agents.base_agent import AgentOutputError
from app.agents.retry import ModelQuotaExhausted
from app.llm.errors import describe_failure

REQUEST = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")


def status_error(cls, code, message="boom"):
    return cls(message, response=httpx.Response(code, request=REQUEST), body=None)


@pytest.mark.parametrize(
    "error, message",
    [
        (
            ModelQuotaExhausted(
                "The AI model's usage limit (m) is used up; it resets later today."
            ),
            "The AI model's usage limit (m) is used up; it resets later today.",
        ),
        (
            status_error(groq.AuthenticationError, 401),
            "The AI model provider rejected the API key. An administrator needs to check GROQ_API_KEY.",
        ),
        (
            groq.APIConnectionError(request=REQUEST),
            "Could not reach the AI model provider. Try again in a few minutes.",
        ),
        (
            groq.APITimeoutError(request=REQUEST),
            "Could not reach the AI model provider. Try again in a few minutes.",
        ),
        (
            status_error(groq.RateLimitError, 429),
            (
                "The AI model provider's rate limit was still reached after several retries. "
                "Try again in a few minutes."
            ),
        ),
        (
            RuntimeError("Error code: 429 - rate_limit_exceeded"),
            (
                "The AI model provider's rate limit was still reached after several retries. "
                "Try again in a few minutes."
            ),
        ),
        (
            status_error(groq.InternalServerError, 503),
            "The AI model provider had an internal error. Try again in a few minutes.",
        ),
        (
            AgentOutputError("could not parse"),
            "The AI model's answer was incomplete or unusable.",
        ),
        (
            KeyError("x"),
            "Unexpected error (KeyError). The details are in the server logs.",
        ),
    ],
)
def test_describe_failure(error, message):
    assert describe_failure(error) == message


def test_secrets_in_the_exception_never_reach_the_message():
    error = RuntimeError("connect failed for postgresql://app:hunter2@db/vendoriq")
    assert "hunter2" not in describe_failure(error)
