# backend/app/services/certs/judge.py

"""
Deciding which certification mentions are real claims (ADR 0020).

gpt-oss-20b (or, once its daily limit is reached, the next model in
CERT_JUDGE_FALLBACK_MODELS; ADR 0021) reads the passages the pattern scan
found and, for each
mention, says whether the vendor itself currently holds the certification
— with a quote. The answer comes back as a strict JSON schema, and code
then accepts a finding only if:

  - its status is "holds";
  - the quote appears, word for word, in the passage it cites (so the
    model cannot invent evidence);
  - the quote itself names that certification (so a quote about SOC 2
    cannot support ISO 27001). "SOC2_Type2" whose quote names no type is
    kept as "SOC2"; "SOC2" whose quote says "SOC 2 Type II" becomes
    "SOC2_Type2" (ADR 0028);
  - the quote is more than a bare name, unless the name is one of a list
    of them on the vendor's own trust page, as on a badge wall: then the
    list around it is the evidence (ADR 0028).

No passages, no model call. If the model cannot be reached the result says
so in "uncertain" and claims nothing.
"""

import asyncio
import json
from typing import Literal

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field, ValidationError

from app.agents.retry import is_daily_limit, is_rate_limit, rate_limit_wait
from app.agents.structured_output import _failed_generation, with_more_room
from app.guardrails import prompt_guard
from app.guardrails.fence import fence
from app.llm import capacity
from app.llm.config import ReasoningEffort, get_llm, profile
from app.log import get_logger
from app.prompts import load_prompt
from app.services.certs.patterns import (
    CERTS,
    Page,
    Passage,
    find_passages,
    in_cert_list,
    names_cert,
    normalize,
    regulations_named,
    soc2_type,
)
from app.settings import settings

log = get_logger(__name__)

JUDGE_MODEL = "openai/gpt-oss-20b"
PROMPT = load_prompt("cert_judge", 2)
MAX_PASSAGES = 16  # per call: about 5K input tokens at most
# A model capped at about 1,000 output tokens (qwen3.8-27b on Groq's free
# tier) cannot fit findings for 16 passages; 8 fit with room (ADR 0021).
SMALL_OUTPUT_MAX_PASSAGES = 8
PASSAGES_PER_CERT = 3  # the clearest few mentions of each are enough
MIN_QUOTE_CHARS = 12
# Medium effort, not low: at low effort the model paraphrased its quotes
# ("Fabrikam Analytics completed..." for "Fabrikam itself completed..."),
# which verify() then rightly rejects. One call per vendor on the small
# model, so the extra reasoning (about 1,200 tokens) is cheap.
REASONING_EFFORT: ReasoningEffort = "medium"
OUTPUT_BUDGET = 4000
MAX_RATE_LIMIT_RETRIES = 2
UNCHECKED = (
    "Certification mentions were found but could not be checked "
    "(the AI model was unavailable); none are reported."
)


class Finding(BaseModel):
    passage: int = Field(description="Number of the passage the quote is copied from")
    # A string, not an enum: Groq rejects the whole answer when one item
    # misses an enum, even in strict mode (seen with "CBPR"). Names that are
    # not tracked certifications are dropped in verify().
    certification: str = Field(description="Canonical name from the allowed list")
    status: Literal["holds", "in_progress", "expired", "not_the_vendor", "not_a_claim"]
    quote: str = Field(description="Exact text copied from that passage")


class Judgement(BaseModel):
    findings: list[Finding]


def select_passages(
    passages: list[Passage], limit: int = MAX_PASSAGES
) -> list[Passage]:
    """
    At most PASSAGES_PER_CERT per certification and `limit` overall, in page
    order. When there are more than `limit`, breadth comes first: every
    certification's first mention before any certification's second, so a
    small limit never drops a certification for a repeat of another.
    """
    ranked, seen = [], dict.fromkeys(CERTS, 0)
    for index, passage in enumerate(passages):
        rank = min(seen[c] for c in passage.certs)
        for c in passage.certs:
            seen[c] += 1
        if rank < PASSAGES_PER_CERT:
            ranked.append((rank, index, passage))
    kept = sorted(ranked, key=lambda r: (r[0], r[1]))[:limit]
    return [passage for _, _, passage in sorted(kept, key=lambda r: r[1])]


def _prompt(vendor: str, passages: list[Passage]) -> str:
    # Each passage's text fenced, its number on the fence too; the number
    # and source stay where v1 had them, which the badge rule reads (ADR 0045)
    blocks = "\n\n".join(
        f"[{i}] (source: {p.url})\n{fence(p.text, passage=str(i))}"
        for i, p in enumerate(passages, start=1)
    )
    return (
        f"Vendor: {vendor}\n\nAllowed certifications: {', '.join(CERTS)}"
        f"\n\nPassages:\n\n{blocks}"
    )


def _quote(finding: Finding) -> str:
    return normalize(finding.quote).strip(" .\"'")


def locate(finding: Finding, passages: list[Passage]) -> Passage | None:
    """
    The passage the finding's quote is copied from, word for word: the one
    it cites, or else the first other one that holds the quote. The number
    is only a pointer, and the model sometimes gets it wrong (it cited a
    trust page's ISO list as the passage after it, ADR 0045); the quote is
    the evidence, and it must still come from a passage the model was given.
    """
    quote = _quote(finding).lower()
    if not quote:
        return None
    cited = finding.passage - 1
    order = ([cited] if 0 <= cited < len(passages) else []) + [
        i for i in range(len(passages)) if i != cited
    ]
    for i in order:
        if quote in passages[i].text.lower():
            if i != cited:
                log.info(
                    "cert_judge.renumbered",
                    certification=finding.certification,
                    cited=finding.passage,
                    found=i + 1,
                )
            return passages[i]
    return None


def verify(
    finding: Finding, passages: list[Passage], badge_pages: frozenset[str] = frozenset()
) -> tuple[str, str] | None:
    """
    (certification, quote) when the finding holds up against the page; None
    otherwise. badge_pages are the vendor's own trust pages, where a bare
    name in a list of them is a badge (ADR 0028).
    """
    if finding.status != "holds":
        return None
    passage = locate(finding, passages)
    quote = _quote(finding)
    if passage is None:
        _rejected(finding.certification, "not_in_passage")
        return None
    cert = finding.certification
    if not names_cert(cert, quote):
        if cert.startswith("SOC2_") and names_cert("SOC2", quote):
            cert = "SOC2"
        else:
            _rejected(cert, "does_not_name_cert")
            return None
    if cert == "SOC2":
        # The model sometimes answers "SOC2" for "SOC 2 Type II": the quote
        # it gave says which report it is
        cert = soc2_type(quote) or cert
    if len(quote) < MIN_QUOTE_CHARS:
        # A bare name ("SOC 1") is a mention, not a claim, unless it is one
        # of a list of names on the vendor's own trust page: its badges
        # ("soc3 SOC 3"). Anywhere else, a list may be a services menu.
        listed = (
            in_cert_list(passage.text, quote) if passage.url in badge_pages else None
        )
        if listed is None:
            _rejected(cert, "too_short")
            return None
        quote = listed
    return cert, quote


def _rejected(cert: str, reason: str) -> None:
    log.info("cert_judge.quote_rejected", cert=cert, reason=reason)


def judge_chain() -> tuple[str, ...]:
    return tuple(dict.fromkeys((JUDGE_MODEL, *settings.cert_judge_fallback_chain)))


def passage_limit(model: str) -> int:
    """A model with a small output cap gets fewer passages, so its findings fit."""
    cap = profile(model).max_output_tokens
    return (
        SMALL_OUTPUT_MAX_PASSAGES
        if cap is not None and cap < OUTPUT_BUDGET
        else MAX_PASSAGES
    )


class JudgeUnavailable(RuntimeError):
    """Every model in the judge's chain is out of requests."""


async def _ask(vendor: str, passages: list[Passage]) -> tuple[Judgement, list[Passage]]:
    """
    The judgement and the passages it numbers, chosen from all `passages`
    to fit the model that answered. A model whose daily limit is
    reached (or known to be) hands over to the next in the chain (ADR 0021).
    """
    last: Exception | None = None
    for model in judge_chain():
        left = await capacity.available(model)
        if left is not None and left < 1:
            log.info("cert_judge.model_skipped", model=model, left=round(left, 1))
            continue
        sent = select_passages(passages, passage_limit(model))
        try:
            return await _ask_model(model, vendor, sent), sent
        except Exception as e:
            if not (is_rate_limit(e) and is_daily_limit(e, rate_limit_wait(e))):
                raise
            log.warning("cert_judge.daily_limit", model=model)
            last = e
    raise JudgeUnavailable(
        "every certification judge model is out of requests"
    ) from last


async def _ask_model(model: str, vendor: str, passages: list[Passage]) -> Judgement:
    llm = get_llm(
        model_id=model, max_tokens=OUTPUT_BUDGET, reasoning_effort=REASONING_EFFORT
    )
    messages = [
        SystemMessage(content=PROMPT.text),
        HumanMessage(content=_prompt(vendor, passages)),
    ]
    waits = 0
    retried_unreadable = False
    while True:
        structured = llm.with_structured_output(
            Judgement, method="json_schema", strict=True
        )
        try:
            answer = await structured.ainvoke(messages)
            return (
                answer
                if isinstance(answer, Judgement)
                else Judgement.model_validate(answer)
            )
        except Exception as e:  # sorted below: salvage, retry, wait, or re-raise
            salvaged = _salvage(e)
            if salvaged is not None:
                return salvaged
            if _failed_generation(e) is not None and not retried_unreadable:
                # Rejected and unreadable: usually empty, the budget spent on
                # hidden reasoning. Once more with twice the room (ADR 0019).
                log.warning("cert_judge.unreadable_answer_retried", model=model)
                retried_unreadable = True
                llm = with_more_room(llm)
                continue
            wait = rate_limit_wait(e) if is_rate_limit(e) else None
            if (
                wait is None
                or is_daily_limit(e, wait)
                or waits == MAX_RATE_LIMIT_RETRIES
            ):
                raise
            waits += 1
            log.warning(
                "cert_judge.rate_limited", model=model, wait_s=round(wait + 1, 1)
            )
            await asyncio.sleep(wait + 1)


def _salvage(error: Exception) -> Judgement | None:
    """
    The findings that fit the schema, from an answer Groq rejected because
    one did not (400 json_validate_failed). None if this is another error,
    or the answer cannot be read at all (cut off, not an object).
    """
    partial = _failed_generation(error)
    if partial is None:
        return None
    try:
        items = json.loads(partial).get("findings")
    except (ValueError, AttributeError):
        return None
    if not isinstance(items, list):
        return None
    findings = []
    for item in items:
        try:
            findings.append(Finding.model_validate(item))
        except ValidationError:
            continue
    log.warning(
        "cert_judge.output_salvaged",
        kept=len(findings),
        dropped=len(items) - len(findings),
    )
    return Judgement(findings=findings)


def empty_result(sources: list[str], uncertain: list[str] | None = None) -> dict:
    return {
        "certifications_found": [],
        "evidence": [],
        "regulatory_frameworks_disclosed": [],
        "uncertain": uncertain or [],
        "explicitly_not_mentioned": [],
        "sources_checked": sources,
    }


async def judge_pages(
    vendor: str, pages: list[Page], badge_pages: frozenset[str] = frozenset()
) -> dict:
    """
    Certifications the vendor holds according to pages, each with a verified
    quote. badge_pages: which of them are the vendor's own trust pages.
    """
    sources = [p.url for p in pages]
    regulations = sorted(set().union(*(regulations_named(p.text) for p in pages)))
    passages = [passage for page in pages for passage in find_passages(page)]
    result = empty_result(sources)
    result["regulatory_frameworks_disclosed"] = regulations
    # Before any passage is chosen, so a dropped one leaves room for another
    # (ADR 0046); recorded in the result, so a cached result still says it
    screened = await prompt_guard.ascreen(
        [p.text for p in passages],
        "vendor page",
        [p.url for p in passages],
    )
    result["injection"] = {
        "status": screened.status,
        "findings": [f.as_dict() for f in screened.findings],
    }
    passages = [passages[i] for i in screened.kept]
    if not passages:
        log.info(
            "cert_judge.skipped", vendor=vendor, reason="no_certification_mentions"
        )
        return result

    log.info(
        "cert_judge.started",
        vendor=vendor,
        passages=len(select_passages(passages)),
        found=len(passages),
    )
    try:
        judgement, chosen = await _ask(vendor, passages)
    except Exception as e:  # noqa: BLE001 - any model failure: report unchecked, claim nothing
        log.warning(
            "cert_judge.failed", vendor=vendor, error=f"{type(e).__name__}: {e}"[:300]
        )
        result["uncertain"] = [UNCHECKED]
        return result

    found: dict[str, str] = {}
    for finding in judgement.findings:
        verified = verify(finding, chosen, badge_pages)
        if verified and verified[0] not in found:
            cert, quote = verified
            source = locate(finding, chosen)  # found, since verify() was
            url = source.url if source else chosen[finding.passage - 1].url
            found[cert] = f'{cert} — "{quote[:300]}" [source: {url}]'

    # A Type 1 or Type 2 report already says SOC 2
    if "SOC2" in found and ({"SOC2_Type1", "SOC2_Type2"} & found.keys()):
        del found["SOC2"]
    result["certifications_found"] = list(found)
    result["evidence"] = list(found.values())
    log.info(
        "cert_judge.finished",
        vendor=vendor,
        certifications=list(found),
        findings=len(judgement.findings),
    )
    return result
