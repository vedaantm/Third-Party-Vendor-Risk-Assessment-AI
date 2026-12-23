# backend/app/llm/errors.py

"""
What a user is told when a model call fails (ADR 0019). The job record
and the result page show this; the logs keep the full exception.
"""

import groq

from app.agents.base_agent import AgentOutputError
from app.agents.retry import ModelQuotaExhausted, is_rate_limit


def describe_failure(error: Exception) -> str:
    if isinstance(error, ModelQuotaExhausted):
        return str(error)
    if isinstance(error, groq.AuthenticationError):
        return (
            "The AI model provider rejected the API key. "
            "An administrator needs to check GROQ_API_KEY."
        )
    if isinstance(error, groq.APIConnectionError):  # timeouts included
        return "Could not reach the AI model provider. Try again in a few minutes."
    if is_rate_limit(error):
        return (
            "The AI model provider's rate limit was still reached after "
            "several retries. Try again in a few minutes."
        )
    if isinstance(error, groq.InternalServerError):
        return (
            "The AI model provider had an internal error. Try again in a few minutes."
        )
    if isinstance(error, AgentOutputError):
        return "The AI model's answer was incomplete or unusable."
    return f"Unexpected error ({type(error).__name__}). The details are in the server logs."
