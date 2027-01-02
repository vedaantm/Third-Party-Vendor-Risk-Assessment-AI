import json
import math
import re
from abc import ABC, abstractmethod
from typing import ClassVar

from langchain_core.messages import SystemMessage, HumanMessage
from app.agents import vendor_content
from app.agents.structured_output import (
    AgentOutput, finish_reason, run_scoring_call, with_more_room,
)
from app.guardrails import grounding
from app.llm.config import current_model, get_llm
from app.log import get_logger
from app.orchestrator.state import VendorRiskState
from app.prompts import Prompt, Texts, load_prompt

log = get_logger(__name__)

# Output tokens per call, hidden reasoning included (ADR 0019)
REASONING_MAX_TOKENS = 2500
SCORING_MAX_TOKENS   = 2000

# The prompts every agent shares (app/prompts/, ADR 0029): Step 1's analysis
# request, and the Step 2 request of an agent with no prompt of its own
ANALYSIS_PROMPT = load_prompt("agent_analysis", 2)
SCORING_PROMPT  = load_prompt("agent_scoring", 1)



def analysis_prompt(domain_data_key: str, vendor_name: str, domain_data: dict) -> str:
    """
    Step 1's request: everything the agent is shown about the vendor. A pure
    function of its input, so the faithfulness judge (tests/eval/
    faithfulness.py, ADR 0033) checks the analysis against exactly the text
    the agent read.
    """
    # Extract sources if present
    sources = domain_data.get("_sources", {})
    sources_text = ""
    if sources:
        sources_text = "\n\nDATA SOURCES (cite these in your reasoning):\n"
        sources_text += "\n".join(
            f"  - {field}: {source}"
            for field, source in sources.items()
            if not field.startswith("_")
        )

    # Also include certification sources if present
    cert_sources = domain_data.get("certifications_sources", {})
    if cert_sources:
        sources_text += "\n\nCERTIFICATION SOURCES:\n"
        sources_text += "\n".join(
            f"  - {cert}: verified at {url}"
            for cert, url in cert_sources.items()
        )

    # Text someone outside wrote is fenced, not in the JSON (ADR 0045)
    inside, outside = vendor_content.split(domain_data)
    return ANALYSIS_PROMPT.render(
        vendor_name=vendor_name,
        domain=domain_data_key.replace("_data", "").upper(),
        data=json.dumps(
            {k: v for k, v in inside.items()
             if not k.startswith("_") and k != "certifications_sources"},
            indent=2,
        ),
        sources=sources_text,
        vendor_content=vendor_content.render(outside),
    )

class BaseAgent(ABC):

    # The agent's system prompt, and its Step 2 prompt (a template)
    system: ClassVar[Prompt]
    scoring: ClassVar[Prompt] = SCORING_PROMPT
    # Other registry texts the agent's prompts are built from
    texts: ClassVar[tuple[Texts, ...]] = ()
    # The scoring pass's JSON schema
    output_schema: ClassVar[type[AgentOutput]] = AgentOutput

    @classmethod
    def prompts(cls) -> tuple[Prompt | Texts, ...]:
        """Every prompt version the agent's requests are built from."""
        return (
            cls.system, ANALYSIS_PROMPT, vendor_content.VENDOR_CONTENT, cls.scoring, *cls.texts
        )

    def __init__(self, model_id: str | None = None):
        # Two LLM instances with separate token budgets, so a long analysis
        # can never take the room the scoring JSON needs.
        #
        # gpt-oss models reason before they answer, and that hidden
        # reasoning counts toward max_tokens (ADR 0019). The old budgets
        # (1,200 and 1,500) left some calls no room for the answer at all.
        # Step 1 keeps its default reasoning effort — the analysis is the
        # thinking — and gets room for it. Step 2 only turns that analysis
        # into the AgentOutput JSON, so it reasons at low effort.
        self.model_id = model_id or current_model()
        self.reasoning_llm = get_llm(
            model_id=self.model_id, temperature=0.0, max_tokens=REASONING_MAX_TOKENS
        )
        self.scoring_llm = get_llm(
            model_id=self.model_id, temperature=0.0, max_tokens=SCORING_MAX_TOKENS,
            reasoning_effort="low",
        )
        # Keep self.llm pointing to scoring for backward compatibility
        # with any subclass that calls self.llm directly
        self.llm = self.scoring_llm

    @property
    def system_prompt(self) -> str:
        return self.system.text

    @property
    @abstractmethod
    def domain_data_key(self) -> str:
        pass

    async def run(self, state: VendorRiskState) -> dict:
        domain_data = state.get(self.domain_data_key, {})
        vendor_name = state.get("vendor_name", "Unknown Vendor")

        # Step 1 — Chain of thought reasoning pass
        agent = type(self).__name__
        log.info("agent.reasoning_started", agent=agent, vendor=vendor_name)
        reasoning = await self._get_reasoning(vendor_name, domain_data)

        # Full model output: debug only, so INFO logs stay one line per step
        log.debug("agent.reasoning", agent=agent, vendor=vendor_name, reasoning=reasoning)

        # Step 2 — Scoring pass informed by the reasoning
        log.info("agent.scoring_started", agent=agent, vendor=vendor_name)
        user_prompt = self._build_user_prompt(vendor_name, domain_data, reasoning)

        messages = [
            SystemMessage(content=self.system_prompt),
            HumanMessage(content=user_prompt)
        ]

        # Errors propagate — including AgentOutputError for unusable output.
        # Previously any failure returned score 0.0 / confidence 0.0, which
        # the meta-agent counted as a real score at full weight, dragging the
        # composite down. Now the caller (routes.py) records the agent as
        # unavailable (None), its weight is redistributed, and the meta-agent
        # routes the evaluation to human review. Rate-limit errors also
        # propagate here, so the retry wrapper in routes.py can retry them.
        # The call requests the AgentOutput JSON schema; see structured_output.
        result = await run_scoring_call(self.llm, messages,
                                        parse=self._parse_json_response, agent=agent,
                                        schema=self.output_schema)
        result["reasoning"] = reasoning
        result["model"] = self.model_id
        result["prompts"] = [p.id for p in self.prompts()]
        # Every figure and citation in the analysis against what it was shown
        # (ADR 0048): a miss costs confidence and is flagged
        data: dict = domain_data if isinstance(domain_data, dict) else {}
        shown = "\n".join((self.system_prompt,
                           analysis_prompt(self.domain_data_key, vendor_name, data),
                           user_prompt))
        checked = grounding.check(reasoning, shown, data)
        result["grounding"] = checked.as_dict()
        if checked.failed:
            result["confidence"] = max(0.0, round(result["confidence"]
                                                  - grounding.CONFIDENCE_PENALTY, 4))
            result["red_flags"] = [*result.get("red_flags", []), checked.red_flag()]
        return result

    async def _get_reasoning(self, vendor_name: str, domain_data: dict) -> str:
        reasoning_prompt = analysis_prompt(self.domain_data_key, vendor_name, domain_data)
        messages = [HumanMessage(content=reasoning_prompt)]
        response = await self.reasoning_llm.ainvoke(messages)
        if not _text(response):
            # Hidden reasoning used the whole budget: retry once with more
            # room, rather than score on an empty analysis.
            log.warning("agent.reasoning_empty", agent=type(self).__name__,
                        finish_reason=finish_reason(response))
            response = await with_more_room(self.reasoning_llm).ainvoke(messages)
        if not _text(response):
            raise AgentOutputError("the analysis step returned no text")
        return response.content
    
    def _build_user_prompt(
        self,
        vendor_name: str,
        domain_data: dict,
        reasoning: str
    ) -> str:
        verdict = verdict_line(reasoning)

        # Include key numeric fields — essential for financial agent to score correctly
        # Keep this list short to avoid context overflow
        key_fields = [
            # Financial
            "net_margin", "gross_margin", "revenue_growth", "debt_equity_ratio",
            "current_ratio", "credit_rating", "years_in_operation", "interest_coverage",
            # Operational
            "company_size", "ebitda", "industry",
            # Compliance
            "certifications_found", "certification_evidence_tiers",
            "ofac_status", "news_red_flags",
        ]
        key_data = {
            k: v for k, v in domain_data.items()
            if k in key_fields and v is not None
        }

        data_str = json.dumps(key_data, indent=2) if key_data else "No structured data available."

        return self.scoring.render(vendor_name=vendor_name, verdict=verdict, key_data=data_str)

    def _parse_json_response(self, raw: str) -> dict:
        log.debug("agent.raw_output", agent=type(self).__name__, raw=raw)
        return parse_agent_output(raw)


def verdict_line(reasoning: str) -> str:
    """The analysis's verdict or recommendation line, else its last line."""
    lines = reasoning.split("\n")
    for line in reversed(lines):
        line = line.strip().replace("**", "")
        if line and ("verdict" in line.lower() or "recommend" in line.lower()):
            return line[:400]
    return lines[-1].strip()[:400] if lines else "Analysis complete."


def _text(message) -> str:
    """A model reply's text, stripped; "" when it has none."""
    content = message.content
    return content.strip() if isinstance(content, str) else ""


class AgentOutputError(Exception):
    """The model's scoring output was missing, unparseable, or out of range."""


def _as_list(value, field: str) -> list:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, list):
        return value
    raise AgentOutputError(f"'{field}' must be a list, got {type(value).__name__}")


def _as_number(value, field: str, low: float, high: float) -> float:
    # bool is a subclass of int — reject it explicitly
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AgentOutputError(f"'{field}' must be a number, got {value!r}")
    value = float(value)
    if not math.isfinite(value) or not (low <= value <= high):
        raise AgentOutputError(f"'{field}' must be in [{low}, {high}], got {value}")
    return value


def validate_agent_output(result) -> dict:
    """
    Enforce the contract the meta-agent relies on. Out-of-range values are
    rejected rather than clamped — a confidence of 85 or a score of 850 means
    the model misread the scale, and guessing the intent would hide that.
    """
    if not isinstance(result, dict):
        raise AgentOutputError(f"expected a JSON object, got {type(result).__name__}")
    if "score" not in result or "confidence" not in result:
        raise AgentOutputError("output is missing 'score' or 'confidence'")

    result["score"]       = _as_number(result["score"], "score", 0.0, 100.0)
    result["confidence"]  = _as_number(result["confidence"], "confidence", 0.0, 1.0)
    result["evidence"]    = _as_list(result.get("evidence"), "evidence")
    result["red_flags"]   = _as_list(result.get("red_flags"), "red_flags")
    result["explanation"] = str(result.get("explanation") or "")
    return result


def parse_agent_output(raw: str) -> dict:
    """
    Parse and validate the Step 2 scoring JSON. Raises AgentOutputError when
    nothing trustworthy can be recovered — never invents a score.
    """
    if not raw or not raw.strip():
        raise AgentOutputError("empty model response (context overflow likely)")

    # Try full JSON parse first
    cleaned = re.sub(r"```(?:json)?", "", raw).strip().strip("`").strip()
    start = cleaned.find("{")
    end   = cleaned.rfind("}") + 1
    if start != -1 and end > start:
        try:
            return validate_agent_output(json.loads(cleaned[start:end]))
        except json.JSONDecodeError:
            pass   # fall through to truncation salvage

    # JSON was truncated — salvage only if BOTH score and confidence made it
    # out. (The old fallback invented confidence = 0.75 when it was missing.)
    # Anything after the cut-off — including red flags — is lost, so the
    # salvaged result says so explicitly rather than looking clean.
    score_match       = re.search(r'"score"\s*:\s*(\d+(?:\.\d+)?)', raw)
    confidence_match  = re.search(r'"confidence"\s*:\s*(\d+(?:\.\d+)?)', raw)
    explanation_match = re.search(r'"explanation"\s*:\s*"([^"]{10,})"', raw)

    if score_match and confidence_match:
        log.warning("agent.output_salvaged", reason="truncated_json",
                    score=float(score_match.group(1)))
        return validate_agent_output({
            "score":       float(score_match.group(1)),
            "confidence":  float(confidence_match.group(1)),
            "explanation": explanation_match.group(1)[:300] if explanation_match
                           else "Truncated response — score salvaged",
            "evidence":    [],
            "red_flags":   ["Agent output was truncated — red flags may be incomplete"],
            "truncated":   True,
        })

    raise AgentOutputError(f"could not parse scoring output: {raw[:200]!r}")