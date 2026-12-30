"""
The promptfoo provider for the per-prompt regression tests (ADR 0035).

Each test names a specialist agent and the domain data it is shown. This
runs that agent the way the pipeline does (app/agents, its prompts from
app/prompts, run_agent_with_retry) and returns what the meta-agent would
receive. promptfoo's own prompt text is not used: what is tested is the
production request, so a test can't pass on a copy of a prompt.

Every model call goes through the eval response cache (ADR 0026), kept in
this folder's llm_cache/ apart from the eval harness's, so `harness.py
--prune` never deletes a prompt test's answers. PROMPT_TESTS_CACHE:

  only (default, CI)  a stored answer is replayed; a missing one fails the
                      test with what to run, and no model is called
  use                 a missing answer is asked of the model and stored
"""

import os
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app.agents.compliance_agent import run_compliance_agent
from app.agents.financial_agent import run_financial_agent
from app.agents.operational_agent import run_operational_agent
from app.agents.reputation_agent import run_reputation_agent
from app.agents.retry import ModelQuotaExhausted, run_agent_with_retry
from app.agents.strategic_agent import run_strategic_agent
from app.llm.config import PRIMARY_MODEL
from app.llm.response_cache import (
    MODES,
    ResponseCache,
    ResponseCacheMiss,
    caching,
)

LLM_CACHE = Path(__file__).resolve().parent / "llm_cache"

RUNNERS = {
    "financial": run_financial_agent,
    "compliance": run_compliance_agent,
    "operational": run_operational_agent,
    "reputation": run_reputation_agent,
    "strategic": run_strategic_agent,
}

# What the meta-agent reads from an agent, plus the analysis it rests on
OUTPUT_FIELDS = (
    "score",
    "confidence",
    "explanation",
    "evidence",
    "red_flags",
    "reasoning",
)

RECORD_HINT = (
    "run `make eval-prompts-record` (it asks the model for what is missing) "
    "and commit the new files in backend/tests/promptfoo/llm_cache/"
)


def cache_mode() -> str:
    mode = os.environ.get("PROMPT_TESTS_CACHE", "only")
    if mode not in MODES or mode == "refresh":
        raise ValueError(f"PROMPT_TESTS_CACHE must be only or use, not {mode!r}")
    return mode


def state_for(test_vars: dict) -> tuple[str, dict]:
    agent = test_vars.get("agent")
    if agent not in RUNNERS:
        raise ValueError(f"unknown agent {agent!r}; one of {', '.join(RUNNERS)}")
    data = test_vars.get("data")
    if not isinstance(data, dict):
        raise TypeError("vars.data must be the agent's domain data, a mapping")
    vendor = test_vars.get("vendor")
    if not isinstance(vendor, str) or not vendor.strip():
        raise TypeError("vars.vendor must be the vendor's name")
    return agent, {"vendor_name": vendor, f"{agent}_data": data}


async def call_api(prompt: str, options: dict, context: dict) -> dict:
    try:
        agent, state = state_for(context.get("vars") or {})
        cache = ResponseCache(LLM_CACHE, cache_mode())  # type: ignore[arg-type]
    except (TypeError, ValueError) as e:
        return {"error": f"bad test: {e}"}
    try:
        with caching(cache):
            result = await run_agent_with_retry(RUNNERS[agent], state, agent)
    except ResponseCacheMiss:
        return {"error": f"the cache has no answer for this test: {RECORD_HINT}"}
    except ModelQuotaExhausted as e:
        return {"error": f"not tried: {e}"}
    if result.get("fallback") or result.get("model") != PRIMARY_MODEL:
        # A fallback model's answer would be stored as if it were the main model's
        return {"error": f"answered by {result.get('model')}, not {PRIMARY_MODEL}"}
    return {
        "output": {k: result.get(k) for k in OUTPUT_FIELDS},
        "metadata": {
            "model": result["model"],
            "prompts": result.get("prompts", []),
            "cache": cache.stats.as_dict(),
            "cache_keys": sorted(cache.used),
        },
    }
