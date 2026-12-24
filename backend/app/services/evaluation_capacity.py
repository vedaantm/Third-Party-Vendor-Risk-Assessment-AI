# backend/app/services/evaluation_capacity.py

"""
Whether the Groq account can finish an evaluation, checked before it
starts (ADR 0021).

An evaluation that starts without the model requests it needs fails part
way: agents come back unavailable and the requests it did spend are
wasted. So POST /evaluate first secures what the whole evaluation needs,
on each chain's models in order (llm/capacity.py), and refuses with 503
and Retry-After if the account cannot cover it. The refusal costs the
organisation nothing: it is checked before the hourly evaluation limit.
"""

import math

from app.agents.retry import REQUESTS_PER_AGENT, agent_chain
from app.llm import capacity
from app.orchestrator.pipeline import AGENTS
from app.services.certs.judge import judge_chain

# AGENTS: the specialist agents the pipeline runs, each making
# REQUESTS_PER_AGENT calls on one model
__all__ = ["AGENTS", "CERT_JUDGE_REQUESTS", "needs", "refusal", "secure"]
# Certification checks: at most two judge calls for the vendor's web pages
# (its own pages, then search results when too few hold up: ADR 0024) and
# one for its SEC filings (a cache hit makes none)
CERT_JUDGE_REQUESTS = 3


def needs() -> list[capacity.Need]:
    return [
        capacity.Need(
            "analysis agents",
            agent_chain(),
            len(AGENTS) * REQUESTS_PER_AGENT,
            unit=REQUESTS_PER_AGENT,
        ),
        capacity.Need("certification checks", judge_chain(), CERT_JUDGE_REQUESTS),
    ]


async def secure(evaluation_id: str) -> capacity.Plan:
    return await capacity.secure(needs(), hold_id=evaluation_id)


def refusal(plan: capacity.Plan) -> str:
    minutes = max(1, math.ceil(plan.retry_after / 60))
    wait = f"about {minutes} minute{'s' if minutes != 1 else ''}"
    if minutes >= 90:
        hours = round(minutes / 60)
        wait = f"about {hours} hour{'s' if hours != 1 else ''}"
    return (
        "The AI models' daily capacity is used up for now, so this evaluation "
        f"could not finish ({' and '.join(plan.short)}). Capacity refills "
        f"gradually; try again in {wait}."
    )
