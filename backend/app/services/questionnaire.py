# backend/app/services/questionnaire.py
"""
The vendor security questionnaire (Phase 5 item 1, ADR 0052).

The questions are a JSON Schema (app/questionnaires/vendoriq_security_v1.json):
one property per question, each an {"answer": yes | no | not_applicable,
"comment": "..."} object. The portal shows them, and every answer a vendor
or a client sends is validated against that schema, so the file is the
one contract for both.

Each answer row has a status:

    suggested   filled in from a parsed document by autofill() below
    answered    the vendor's own answer (or the vendor confirmed a suggestion)
    accepted    the client accepted the suggested or answered value as it is
    edited      the client replaced it with their own
    unanswered  nothing yet

Accepted and edited answers are the client's review: neither the vendor
nor autofill changes them afterwards.

Autofill is code, not the model: a few questions can be answered from
the facts a SOC 2 report or ISO 27001 certificate already yielded, and
only from a fact whose quote was found on its page (citations.py), in a
document with no text addressed to an AI model. Each suggestion keeps the
document, page and quote, so the client can check it. It never overwrites
an answer a person gave.
"""

import json
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from app.db.models import QuestionnaireAnswer, VendorDocument
from app.services.documents.assessment import (
    CORROBORATED,
    MODIFIED_OPINIONS,
    VERIFIED_DOCUMENT,
)

SCHEMA_PATH = Path(__file__).parents[1] / "questionnaires" / "vendoriq_security_v1.json"
ANSWERS = ("yes", "no", "not_applicable")
VERIFIED_REGISTRY = "VERIFIED_REGISTRY"
# Statuses a person set; autofill leaves them alone
HUMAN = frozenset({"answered", "accepted", "edited"})
# The client's review: the vendor can't change these
REVIEWED = frozenset({"accepted", "edited"})
# A suggestion from a verified quote; below a person's own answer
SUGGESTION_CONFIDENCE = 0.9


class InvalidAnswers(ValueError):
    """What the schema refused, one message per problem."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


@lru_cache(maxsize=1)
def schema() -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(loaded)
    return loaded


@lru_cache(maxsize=1)
def _validator() -> Draft202012Validator:
    return Draft202012Validator(schema())


def question_ids() -> list[str]:
    return list(schema()["properties"])


def definition() -> dict[str, Any]:
    """The questionnaire as the portal shows it: sections, in order."""
    doc = schema()
    by_section: dict[str, list[dict[str, Any]]] = {}
    for qid, spec in doc["properties"].items():
        by_section.setdefault(spec["x-section"], []).append(
            {"id": qid, "text": spec["title"], "autofill": "x-autofill" in spec}
        )
    return {
        **doc["x-questionnaire"],
        "title": doc["title"],
        "description": doc["description"],
        "answers": list(ANSWERS),
        "sections": [
            {**section, "questions": by_section.get(section["id"], [])}
            for section in doc["x-sections"]
        ],
        "schema": doc,
    }


def validate(answers: Any) -> dict[str, dict[str, Any]]:
    """The answers, checked against the schema. Raises InvalidAnswers."""
    if not isinstance(answers, dict) or not answers:
        raise InvalidAnswers(["send at least one answer, keyed by question id"])
    errors = sorted(_validator().iter_errors(answers), key=lambda e: list(e.path))
    if errors:
        problems = []
        for error in errors[:20]:
            where = "/".join(str(p) for p in error.path) or "answers"
            problems.append(f"{where}: {error.message}"[:300])
        raise InvalidAnswers(problems)
    return {
        qid: {"answer": a["answer"], "comment": (a.get("comment") or "").strip()}
        for qid, a in answers.items()
    }


# ── Autofill from parsed documents ──────────────────────────────────────


@dataclass(frozen=True)
class Suggestion:
    answer: str
    document_id: str
    page: int
    quote: str


def _field(doc: VendorDocument, name: str) -> dict[str, Any] | None:
    """A verified citation from the document, or None."""
    fields = (doc.extracted or {}).get("fields") or {}
    value = fields.get(name)
    if isinstance(value, dict) and value.get("verified") is True:
        return value
    return None


def _usable(doc: VendorDocument, kind: str) -> bool:
    extracted = doc.extracted or {}
    return (
        doc.parse_status == "parsed"
        and doc.kind == kind
        and not extracted.get("suspicious_instructions")
    )


def _period_end(doc: VendorDocument) -> date:
    cited = _field(doc, "period_end") or _field(doc, "expiry_date")
    try:
        return date.fromisoformat(str(cited["value"])) if cited else date.min
    except ValueError:
        return date.min


def _suggest(doc: VendorDocument, cited: dict[str, Any], answer: str) -> Suggestion:
    return Suggestion(
        answer=answer,
        document_id=doc.id,
        page=int(cited["page"]),
        quote=str(cited["quote"]),
    )


def _listed(doc: VendorDocument, name: str) -> Suggestion | None:
    """yes when the report names at least one (the list itself is quoted)."""
    cited = _field(doc, name)
    if cited and isinstance(cited.get("value"), list) and cited["value"]:
        return _suggest(doc, cited, "yes")
    return None


def _criterion(doc: VendorDocument, word: str) -> Suggestion | None:
    cited = _field(doc, "trust_services_criteria")
    if not cited or not isinstance(cited.get("value"), list):
        return None
    named = " ".join(str(c) for c in cited["value"]).lower()
    if word in named and word in str(cited["quote"]).lower():
        return _suggest(doc, cited, "yes")
    return None


def _rule(name: str, doc: VendorDocument) -> Suggestion | None:
    if name == "soc2_type2_current":
        cited = _field(doc, "report_type")
        if doc.evidence_tier == VERIFIED_DOCUMENT and cited and cited.get("value") == 2:
            return _suggest(doc, cited, "yes")
        return None
    if name == "soc2_opinion_unqualified":
        cited = _field(doc, "opinion")
        if not cited:
            return None
        if cited.get("value") == "unqualified":
            return _suggest(doc, cited, "yes")
        if cited.get("value") in MODIFIED_OPINIONS:
            return _suggest(doc, cited, "no")
        return None
    if name == "iso27001_current":
        cited = _field(doc, "expiry_date")
        if doc.evidence_tier in (CORROBORATED, VERIFIED_REGISTRY) and cited:
            return _suggest(doc, cited, "yes")
        return None
    if name == "soc2_subservice_organisations":
        return _listed(doc, "subservice_organisations")
    if name == "soc2_cuecs":
        return _listed(doc, "complementary_user_entity_controls")
    if name == "soc2_availability":
        return _criterion(doc, "availability")
    if name == "soc2_confidentiality":
        return _criterion(doc, "confidentiality")
    if name == "soc2_control_exceptions":
        exceptions = (doc.extracted or {}).get("fields", {}).get("control_exceptions")
        for item in exceptions or []:
            if isinstance(item, dict) and item.get("verified") is True:
                return _suggest(doc, item, "yes")
        return None
    raise KeyError(f"no autofill rule {name!r}")


RULE_KINDS = {
    "iso27001_current": "iso27001",
}


def suggestions(documents: list[VendorDocument]) -> dict[str, Suggestion]:
    """
    What the engagement's documents answer, by question id. The newest
    report of each kind (by audit period end or certificate expiry) that
    yields an answer wins.
    """
    out: dict[str, Suggestion] = {}
    for qid, spec in schema()["properties"].items():
        rule = spec.get("x-autofill")
        if rule is None:
            continue
        kind = RULE_KINDS.get(rule, "soc2")
        candidates = sorted(
            (d for d in documents if _usable(d, kind)), key=_period_end, reverse=True
        )
        for doc in candidates:
            found = _rule(rule, doc)
            if found is not None:
                out[qid] = found
                break
    return out


def apply_suggestions(
    existing: dict[str, QuestionnaireAnswer], found: dict[str, Suggestion]
) -> tuple[list[QuestionnaireAnswer], list[str]]:
    """
    (new rows to add, question ids changed). A row a person answered is
    left as it is; a suggestion replaces an older suggestion or nothing.
    """
    new: list[QuestionnaireAnswer] = []
    changed: list[str] = []
    for qid, s in found.items():
        row = existing.get(qid)
        if row is not None and row.status in HUMAN:
            continue
        value = {"answer": s.answer, "comment": ""}
        if row is None:
            row = QuestionnaireAnswer(question_id=qid)
            new.append(row)
        elif (
            row.status == "suggested"
            and row.value == value
            and row.source_document_id == s.document_id
            and row.source_page == s.page
        ):
            continue
        row.value = value
        row.status = "suggested"
        row.source_document_id = s.document_id
        row.source_page = s.page
        row.source_quote = s.quote
        row.confidence = SUGGESTION_CONFIDENCE
        changed.append(qid)
    return new, changed
