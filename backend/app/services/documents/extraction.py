"""
Read a SOC 2 report or ISO 27001 certificate into structured facts with the
LLM, as structured output (ADR 0002), using the versioned prompts in
app/prompts.

The document text is fenced in <vendor_content source=...> and the prompt
says it's data, never instructions. Anything that looks like the closing tag
inside the document is defused first, so the text can't end the fence early.
"""

from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel

from app.guardrails.fence import attribute, defuse
from app.llm.config import get_llm
from app.log import get_logger
from app.prompts import Prompt, load_prompt
from app.services.documents.schemas import Iso27001Certificate, Soc2Report

log = get_logger(__name__)

# Enough for a long SOC 2 report's text within the model's context; the rest
# is cut, and the result records that it was.
MAX_DOCUMENT_CHARS = 120_000
MAX_OUTPUT_TOKENS = 4_000

PROMPTS: dict[str, tuple[Prompt, type[BaseModel]]] = {
    "soc2": (load_prompt("soc2_extraction", 1), Soc2Report),
    "iso27001": (load_prompt("iso27001_extraction", 1), Iso27001Certificate),
}


class ExtractionError(RuntimeError):
    """The model's reply couldn't be read into the schema."""


# The fence is shared with scraped text (app/guardrails/fence.py, ADR 0045)
_defuse = defuse
_source_label = attribute


def fence_document(
    pages: list[str], filename: str, order: list[int] | None = None
) -> tuple[str, bool]:
    """
    The pages as one fenced block, and whether it had to be cut short.

    A document over MAX_DOCUMENT_CHARS is cut. Which pages stay follows
    `order` (1-based page numbers, most important first; sections.py's
    reading_order for a SOC 2 report), else the pages as they come. The
    kept pages are still sent in page order, each under its own number,
    with one line saying which were left out, so every citation keeps
    pointing at the right page.
    """
    chunks = {n: f"[page {n}]\n{_defuse(t)}\n" for n, t in enumerate(pages, start=1)}
    kept: set[int] = set()
    used, truncated = 0, False
    for number in order or list(chunks):
        chunk = chunks.get(number)
        if chunk is None or number in kept:
            continue
        if used + len(chunk) > MAX_DOCUMENT_CHARS:
            truncated = True
            if order is None:
                break  # as before: the rest of the document goes
            continue  # a later, shorter page of a lower section may still fit
        kept.add(number)
        used += len(chunk)
    truncated = truncated or len(kept) < len(chunks)
    body = [chunks[n] for n in sorted(kept)]
    if truncated:
        left_out = [n for n in chunks if n not in kept]
        body.append(
            f"[pages left out, the document is too long to read whole: "
            f"{_ranges(left_out)}]\n"
        )
    fenced = (
        f'<vendor_content source="{_source_label(filename)}">\n'
        + "".join(body)
        + "</vendor_content>"
    )
    return fenced, truncated


def _ranges(numbers: list[int]) -> str:
    """[3, 4, 5, 9] -> "3-5, 9"."""
    out: list[str] = []
    for n in numbers:
        if out and n == int(out[-1].split("-")[-1]) + 1:
            out[-1] = f"{out[-1].split('-')[0]}-{n}"
        else:
            out.append(str(n))
    return ", ".join(out)


async def extract(
    kind: str, pages: list[str], filename: str, order: list[int] | None = None
) -> dict[str, Any]:
    """
    {"prompt": "<name>.v<N>", "truncated": bool, "fields": <schema dump>}.
    Raises ExtractionError when the reply doesn't fit the schema; API errors
    propagate to the caller, which records the failure.
    """
    prompt, schema = PROMPTS[kind]
    fenced, truncated = fence_document(pages, filename, order)
    messages = [
        SystemMessage(content=prompt.text),
        HumanMessage(content=fenced),
    ]
    llm = get_llm(max_tokens=MAX_OUTPUT_TOKENS)
    structured = llm.with_structured_output(
        schema, method="json_schema", include_raw=True
    )
    # include_raw=True: a dict with "raw", "parsed" and "parsing_error"
    out: dict[str, Any] = await structured.ainvoke(messages)  # type: ignore[assignment]
    parsed = out.get("parsed")
    if parsed is None:
        log.warning(
            "documents.schema_mismatch",
            kind=kind,
            error=str(out.get("parsing_error"))[:300],
        )
        raise ExtractionError("the model's reply didn't match the extraction schema")
    return {
        "prompt": prompt.id,
        "truncated": truncated,
        "fields": parsed.model_dump(mode="json"),
    }
