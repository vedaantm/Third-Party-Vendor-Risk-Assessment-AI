# backend/app/agents/structured_output.py

"""
The specialist agents' scoring output, requested as structured output.

The scoring call passes AgentOutput to the model as a JSON schema
(Groq response_format=json_schema), so the API returns a JSON object of
that shape instead of free text we have to search for braces in.
validate_agent_output still runs on the result as a second check — the
meta-agent relies on its exact rules (no clamping, lists normalised).

The schema is sent with strict=true: Groq constrains decoding to it, so
the JSON always parses and keeps its bounds — unless max_tokens cuts it
off. gpt-oss models reason before they answer and that hidden reasoning
counts toward max_tokens, so a long think can leave no room for the JSON
(the cause of the empty compliance and strategic scores in early runs).
Output cut off that way is retried once, with twice the budget and low
reasoning effort (ADR 0019). Only if the retry is cut off too does the old
text parser (parse_agent_output) get the partial text: it salvages score
and confidence when both made it out, flagged as truncated, and raises
AgentOutputError otherwise — a missing score is never invented.

Cut off shows up two ways:

  - Groq rejects the partial output with 400 json_validate_failed and puts
    it in 'failed_generation'.
  - The response arrives with finish_reason "length" and no parsed object.

AGENT_STRUCTURED_OUTPUT=false switches back to the plain text call, so the
two modes can be compared in evals.
"""

from collections.abc import Callable
from typing import Literal

from pydantic import BaseModel, Field

from app.log import get_logger
from app.settings import settings

log = get_logger(__name__)


class AgentOutput(BaseModel):
    """What every specialist agent's scoring pass must return."""

    score: float = Field(ge=0, le=100, description="0-100, higher means lower risk")
    explanation: str = Field(description="One sentence")
    evidence: list[str] = Field(description="Facts the score rests on, with sources")
    confidence: float = Field(ge=0, le=1, description="0.0-1.0")
    red_flags: list[str] = Field(description="Concerns a buyer must see; empty if none")


class Adjustment(BaseModel):
    """A move of one computed financial sub-score (app/scoring/financial.py, ADR 0048)."""

    sub_score: Literal["liquidity", "solvency", "profitability", "revenue_stability"]
    points: float = Field(ge=-10, le=10, description="-10 to +10")
    justification: str = Field(description="Why the computed figure misjudges this vendor")


class FinancialOutput(AgentOutput):
    """The financial agent's scoring pass: its adjustments; its score is not used."""

    adjustments: list[Adjustment] = Field(
        description="Only where a computed sub-score is wrong for this vendor; usually empty"
    )


def _failed_generation(error: Exception) -> str | None:
    """The partial output Groq attaches to a json_validate_failed 400, if this is one."""
    body = getattr(error, "body", None)
    if not isinstance(body, dict):
        return None
    detail = body.get("error", body)
    if not isinstance(detail, dict) or detail.get("code") != "json_validate_failed":
        return None
    return detail.get("failed_generation") or ""


def finish_reason(message) -> str | None:
    metadata = getattr(message, "response_metadata", None) or {}
    return metadata.get("finish_reason")


def with_more_room(llm):
    """
    The same model with twice the token budget and low reasoning effort,
    for a call whose output was cut off.
    """
    from app.llm.config import effort_for, output_budget

    model = getattr(llm, "model_name", "") or ""
    budget = output_budget(model, (getattr(llm, "max_tokens", None) or 1000) * 2)
    return llm.model_copy(update={"max_tokens": budget,
                                  "reasoning_effort": effort_for(model, "low") or "low"})


async def run_scoring_call(llm, messages: list, parse: Callable[[str], dict],
                           agent: str = "",
                           schema: type[AgentOutput] = AgentOutput) -> dict:
    """
    Make the scoring call and return a validated output dict.

    parse is the text parser (BaseAgent._parse_json_response): it validates
    and raises AgentOutputError when nothing trustworthy can be recovered.
    Rate-limit and other API errors propagate, for the caller's retry.
    """
    if not settings.agent_structured_output:
        response = await llm.ainvoke(messages)
        return parse(response.content)

    # Imported here: base_agent imports this module
    from app.agents.base_agent import validate_agent_output

    for attempt in (1, 2):
        structured = llm.with_structured_output(
            schema, method="json_schema", include_raw=True, strict=True)
        last = attempt == 2
        try:
            out = await structured.ainvoke(messages)
        except Exception as e:
            partial = _failed_generation(e)
            if partial is None:
                raise
            log.warning("agent.output_cut_off", agent=agent, reason="json_validate_failed",
                        partial_chars=len(partial), attempt=attempt)
            if last:
                return parse(partial)
            llm = with_more_room(llm)
            continue

        if out.get("parsed") is not None:
            return validate_agent_output(out["parsed"].model_dump())

        raw = out["raw"]
        if finish_reason(raw) == "length" and not last:
            log.warning("agent.output_cut_off", agent=agent, reason="length",
                        partial_chars=len(raw.content or ""), attempt=attempt)
            llm = with_more_room(llm)
            continue

        log.warning("agent.schema_mismatch", agent=agent,
                    error=str(out.get("parsing_error"))[:300])
        return parse(raw.content)

    raise AssertionError("unreachable")  # pragma: no cover
