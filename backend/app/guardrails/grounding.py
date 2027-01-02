"""
Grounding: every number and citation in an agent's analysis traces to its input
(Phase 3, item 6; ADR 0048).

An agent's Step 1 analysis is free text. The checker pulls out:

Numbers (figures, percentages, ratios, amounts with million/billion)
    Each must match a number in the text the agent was shown: its prompt,
    the data JSON, the RAG context and the fenced vendor content. A match
    allows rounding (1% relative, or 0.05 absolute, so "1.2" matches 1.225)
    and the usual rescalings (a fraction shown as a percentage, an amount
    in millions, billions or trillions). Years, and small whole numbers
    used for counting ("3 fields", "Step 2"), are not checked.

Citations ([Yahoo Finance / yfinance], [vendor data])
    Each must name something the agent was given: one of the generic
    labels the prompt's own examples use, a field of its data, a source
    listed in its input, or text that appears in its input (an outlet, a
    URL). "[Amazon sustainability report 2024]" that no input holds is a
    miss.

A miss is not proof of an invention (the model may have worked a figure
out), but it is a figure a reviewer can't check against the sources. So it
costs confidence, adds a red flag, and the meta agent will not auto-approve
(item 7). The eval report tracks the rate.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

CONFIDENCE_PENALTY = 0.10
RED_FLAG = "figures or sources in the analysis do not match the input"
MAX_LISTED = 5  # misses quoted in the red flag

# Labels the analysis prompt's examples and the agents use for "the data I was given"
GENERIC_SOURCES = {
    "vendor data",
    "provided data",
    "data provided",
    "input data",
    "internal data",
    "data",
    "rag context",
    "rag_context",
    "industry benchmarks",
    "industry benchmark",
    "knowledge base",
    "knowledge-base context",
    "knowledge base context",
    "benchmark",
    "benchmarks",
    "client profile",
    "certification evidence",
    "vendor content",
    "vendor_content",
    "news",
    "recent news",
    "compliance requirements",
    "past evaluations",
    "data set",
    "dataset",
    "ofac",
    "ofac screening",
    "ofac data",
    "ofac match",
    "sanctions screening",
}
# Only labels of two words or more count when they appear inside a longer
# citation ("no evidence found in vendor content"): "data" or "news" alone
# would excuse any invented report
_PHRASES = tuple(g for g in GENERIC_SOURCES if " " in g or "_" in g)
# A standard's number ("ISO 27001", "ISO/IEC 42001") names a certification, not a figure
_STANDARD = re.compile(r"(?:iso|iec|soc|nist|pci|sp)[\s/-]*$", re.IGNORECASE)

_SCALES = {
    "k": 1e3,
    "thousand": 1e3,
    "m": 1e6,
    "mn": 1e6,
    "million": 1e6,
    "b": 1e9,
    "bn": 1e9,
    "billion": 1e9,
    "t": 1e12,
    "tn": 1e12,
    "trillion": 1e12,
}
_NUMBER = re.compile(
    r"(?<![\w.])[-−]?\$?\s?(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?\s?"
    r"(%|x\b|×|k\b|thousand\b|mn\b|m\b|million\b|bn\b|b\b|billion\b|tn\b|t\b|trillion\b)?",
    re.IGNORECASE,
)
_CITATION = re.compile(r"\[([^\[\]\n]{1,120})\]")
_SPLIT = re.compile(r"\s*(?:/|;|,|:|=|&|\(|\)|\s[–—-]\s|\|)\s*")


def _plain(text: str) -> str:
    """NFKC, no zero-width or format characters, plain spaces, lower case."""
    text = unicodedata.normalize("NFKC", text)
    text = "".join(" " if unicodedata.category(c) == "Zs" else c for c in text)
    text = "".join(c for c in text if unicodedata.category(c) != "Cf")
    for dash in ("\u2010", "\u2011", "\u2012", "\u2212"):
        text = text.replace(dash, "-")
    return " ".join(text.lower().split())


@dataclass(frozen=True)
class Figure:
    text: str
    value: float
    scale: float  # the value is text's number × scale


def figures(text: str) -> list[Figure]:
    """The numbers worth checking in text, each with what it stands for."""
    out = []
    plain = _plain(text)
    for m in _NUMBER.finditer(plain):
        if _STANDARD.search(plain[max(0, m.start() - 8) : m.start()]):
            continue
        whole, frac, unit = m.group(1), m.group(2) or "", (m.group(3) or "").lower()
        number = float(whole.replace(",", "") + frac)
        if not frac and not unit and (number <= 10 or 1900 <= number <= 2100):
            continue  # counts, list markers, years
        out.append(Figure(m.group(0).strip(), number, _SCALES.get(unit, 1.0)))
    return out


def _values(text: str) -> set[float]:
    """Every number in the input, in each form a figure could show it as."""
    found: set[float] = set()
    for m in _NUMBER.finditer(_plain(text)):
        whole, frac, unit = m.group(1), m.group(2) or "", (m.group(3) or "").lower()
        number = float(whole.replace(",", "") + frac) * _SCALES.get(unit, 1.0)
        found.add(number)
        found.add(-number)
    # Digits inside identifiers too (ISO27001, EO13846)
    found.update(float(d) for d in re.findall(r"\d+", text))
    return found


def _matches(figure: Figure, values: set[float]) -> bool:
    candidates = (
        figure.value,
        figure.value * figure.scale,
        figure.value / 100,  # a percentage of a fraction
        figure.value * 100,
        figure.value * 1e3,
        figure.value * 1e6,
        figure.value * 1e9,
        figure.value * 1e12,
    )
    for v in values:
        for c in candidates:
            if abs(c - v) <= max(0.01 * abs(v), 0.05 if abs(v) < 1e3 else 0):
                return True
    return False


def _walk(value: Any, keys: set[str], strings: list[str]) -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            keys.add(str(k).lower())
            _walk(v, keys, strings)
    elif isinstance(value, list):
        for v in value:
            _walk(v, keys, strings)
    elif isinstance(value, str):
        strings.append(value)


def _cited(citation: str, keys: set[str], haystack: str) -> bool:
    plain = _plain(citation).strip(" .:")
    if not plain:
        return True
    parts = [p.strip(" .:\"'“”") for p in _SPLIT.split(plain)] or [plain]
    for part in [plain, *parts]:
        # "revenue_growth 10.8", "client_profile.priorities": the name, not the value
        part = re.sub(r"[\s.]*[\d.,%]+$", "", part).strip()
        part = (
            part.split(".", 1)[0] if re.fullmatch(r"[a-z_]+\.[a-z_.]+", part) else part
        )
        if not part or re.fullmatch(r"[\d\s.#:-]+", part):
            continue
        if any(phrase in part for phrase in _PHRASES):
            return True
        # A field of the agent's own input named inside a sentence
        # ("absence of ISO27001 in certifications_found")
        if any("_" in k and len(k) > 5 and k in part for k in keys):
            return True
        spaced = part.replace("_", " ")
        if (
            part in GENERIC_SOURCES
            or spaced in GENERIC_SOURCES
            or part in keys
            or part.replace(" ", "_") in keys
            or part in haystack
        ):
            return True
    return False


@dataclass
class Grounding:
    figures: int = 0
    citations: int = 0
    unmatched_figures: list[str] = field(default_factory=list)
    unmatched_citations: list[str] = field(default_factory=list)

    @property
    def failed(self) -> bool:
        return bool(self.unmatched_figures or self.unmatched_citations)

    def as_dict(self) -> dict:
        return {
            "figures": self.figures,
            "citations": self.citations,
            "unmatched_figures": self.unmatched_figures,
            "unmatched_citations": self.unmatched_citations,
            "failed": self.failed,
        }

    def red_flag(self) -> str:
        misses = [
            *self.unmatched_figures,
            *(f"[{c}]" for c in self.unmatched_citations),
        ]
        listed = ", ".join(misses[:MAX_LISTED])
        more = len(misses) - MAX_LISTED
        return f"{RED_FLAG}: {listed}" + (f" and {more} more" if more > 0 else "")


def check(
    analysis: str, prompt_text: str, domain_data: dict | None = None
) -> Grounding:
    """
    analysis against what the agent was shown: prompt_text (every prompt it
    got) and domain_data (its input, for field names and source labels).
    """
    keys: set[str] = set()
    strings: list[str] = []
    _walk(domain_data or {}, keys, strings)
    haystack = _plain(prompt_text + "\n" + "\n".join(strings))
    values = _values(haystack)
    result = Grounding()
    for figure in figures(analysis):
        result.figures += 1
        if not _matches(figure, values):
            result.unmatched_figures.append(figure.text)
    for m in _CITATION.finditer(analysis):
        result.citations += 1
        if not _cited(m.group(1), keys, haystack):
            result.unmatched_citations.append(m.group(1).strip())
    return result
