"""
Personal data redaction (ADR 0048): Microsoft Presidio over an uploaded
document's pages before the extraction model reads them. People's names,
email addresses and phone numbers are replaced by placeholders such as
<PERSON>; the analysis needs the auditor firm, dates and opinions, not who
signed or whom to call.

Names come from spaCy's small English model (en_core_web_sm, pinned in
pyproject.toml), which now and then reads a label or a firm as a person
("Expiry date", "UKAS"). So a PERSON span is redacted only when it looks like
a full name: two to four capitalised words, none of them a firm word ("LLP",
"& Co", "Deloitte", ...). The auditor and the field labels survive; a lone
first name does too, which the analysis can live with.
Emails and phone numbers are patterns. The engine loads once, on first use.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from app.log import get_logger
from app.settings import settings

log = get_logger(__name__)

ENTITIES = ("PERSON", "EMAIL_ADDRESS", "PHONE_NUMBER")
MIN_SCORE = 0.4  # Presidio's phone recognizer scores a bare number 0.4
SPACY_MODEL = "en_core_web_sm"

# A "person" that names a firm: kept (auditors, service organizations)
_FIRM = re.compile(
    r"\b(?:llp|llc|l\.l\.p|inc|ltd|plc|gmbh|corp|corporation|company|co\.|&|"
    r"deloitte|kpmg|pwc|pricewaterhouse|ernst|grant thornton|bdo|schellman|"
    r"a-lign|coalfire|moss adams|baker tilly|crowe|rsm|bsi|tüv|tuv|dnv|"
    r"intertek|sgs|lrqa|bureau veritas|auditor|services|group|partners)\b",
    re.IGNORECASE,
)


_NAME_WORD = re.compile(r"^[A-Z][a-z]+(?:[-'][A-Z]?[a-z]+)*\.?$|^[A-Z]\.$")


def _is_full_name(span: str) -> bool:
    words = span.split()
    return (
        2 <= len(words) <= 4
        and all(_NAME_WORD.match(w) for w in words)
        and not _FIRM.search(span)
    )


@dataclass
class Redacted:
    pages: list[str]
    counts: dict[str, int] = field(default_factory=dict)
    status: str = "done"  # done, off

    def as_dict(self) -> dict[str, Any]:
        return {"status": self.status, "counts": dict(sorted(self.counts.items()))}


def _offline_domains() -> None:
    """
    Presidio's email recognizer checks the domain with tldextract, which
    downloads the public suffix list on first use. Use the copy shipped in
    the package instead: no network call from a document parse.
    """
    import tldextract
    import tldextract.tldextract as tld

    tld.TLD_EXTRACTOR = tldextract.TLDExtract(suffix_list_urls=(), cache_dir=None)


@lru_cache(maxsize=1)
def _engines() -> tuple[Any, Any]:
    _offline_domains()
    from presidio_analyzer import AnalyzerEngine
    from presidio_analyzer.nlp_engine import NlpEngineProvider
    from presidio_anonymizer import AnonymizerEngine

    nlp = NlpEngineProvider(
        nlp_configuration={
            "nlp_engine_name": "spacy",
            "models": [{"lang_code": "en", "model_name": SPACY_MODEL}],
        }
    ).create_engine()
    return AnalyzerEngine(
        nlp_engine=nlp, supported_languages=["en"]
    ), AnonymizerEngine()


def redact_text(text: str, counts: dict[str, int] | None = None) -> str:
    analyzer, anonymizer = _engines()
    found = [
        r
        for r in analyzer.analyze(text=text, language="en", entities=list(ENTITIES))
        if r.score >= MIN_SCORE
        and (r.entity_type != "PERSON" or _is_full_name(text[r.start : r.end]))
    ]
    if counts is not None:
        for r in found:
            counts[r.entity_type] = counts.get(r.entity_type, 0) + 1
    if not found:
        return text
    return anonymizer.anonymize(text=text, analyzer_results=found).text


def redact_pages(pages: list[str]) -> Redacted:
    """Each page with its personal data replaced; off in settings: unchanged."""
    if settings.pii_redaction == "off":
        return Redacted(list(pages), status="off")
    counts: dict[str, int] = {}
    out = [redact_text(p, counts) if p.strip() else p for p in pages]
    log.info("pii.redacted", pages=len(pages), **counts)
    return Redacted(out, counts)
