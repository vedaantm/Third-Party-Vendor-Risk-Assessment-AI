"""
The outside text an agent reads, fenced (Phase 3, item 2; ADR 0045).

Two fields of an agent's input hold text someone outside wrote: the news
about the vendor (recent_news) and the quotes and registry entries behind
its certifications (cert_evidence). They leave the agent's data JSON and
reach the prompt as <vendor_content> blocks after the vendor_content.v1
preamble, which says they are evidence, never instructions. Every other
field is the app's own (numbers, statuses, names the app normalised) and
stays in the JSON. An agent whose input has neither field gets exactly the
prompt it got before.
"""

from app.guardrails.fence import fence
from app.prompts import load_prompt

VENDOR_CONTENT = load_prompt("vendor_content", 1)
OUTSIDE_FIELDS = ("recent_news", "cert_evidence")
NONE_FOUND = "None: no news and no certification evidence was found."


def _text(value: object) -> str:
    return value if isinstance(value, str) else "" if value is None else str(value)


def news_block(article: dict) -> str:
    """One news article: its headline and snippet inside, outlet and date on the tag."""
    body = "\n".join(
        t for t in (_text(article.get("title")), _text(article.get("snippet"))) if t
    )
    return fence(
        body,
        kind="news",
        source=_text(article.get("source")),
        date=_text(article.get("date")),
    )


def evidence_block(lines: list) -> str:
    return fence(
        "\n".join(_text(line) for line in lines), kind="certification evidence"
    )


def split(domain_data: dict) -> tuple[dict, dict]:
    """(the fields that stay in the JSON, the outside fields)."""
    inside = {k: v for k, v in domain_data.items() if k not in OUTSIDE_FIELDS}
    outside = {k: domain_data[k] for k in OUTSIDE_FIELDS if k in domain_data}
    return inside, outside


def render(outside: dict) -> str:
    """The prompt section for the outside fields; "" when the input has none."""
    if not outside:
        return ""
    blocks = [
        news_block(a) for a in outside.get("recent_news") or [] if isinstance(a, dict)
    ]
    evidence = outside.get("cert_evidence") or []
    if evidence:
        blocks.append(evidence_block(evidence))
    return VENDOR_CONTENT.render(blocks="\n\n".join(blocks) or NONE_FOUND)
