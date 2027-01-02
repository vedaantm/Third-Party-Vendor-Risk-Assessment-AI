# backend/app/services/documents/pipeline.py

"""
Parse one uploaded vendor document: read its text, decide what it is, have
the LLM extract the facts, check them, and give it an evidence tier.

    pages = text.extract_pages(file)          pypdf, no OCR
    kind  = classify.classify(pages)          soc2 / iso27001 / other (code)
    facts = extraction.extract(kind, pages)   LLM, structured output
    facts = citations.verify_all(facts)       quotes matched to the pages (code)
    flags = injection.find_instructions(...)  text addressed to an AI model (code)
            + prompt_guard.screen(pages)      the same, by a classifier (ADR 0046)
    tier  = assessment.assess_*(facts)        the rules in code, never the model

Runs as a background task after the upload, with its own database session,
inside tenant_scope(org_id): the request that queued it is gone, so the
upload hands over the engagement's org (ADR 0011).
The outcome is written to the document row (parse_status, kind, extracted,
evidence_tier, parse_error). Failures are recorded there and logged, never
raised: the upload request has already returned. A parse that runs past
PARSE_TIMEOUT_SECONDS is stopped and recorded as failed.

Parses are in-process background tasks (ADR 0005: one API process), so a
restart loses the ones in flight. At startup, recover_stuck_documents()
deals with what the last process left behind; main_api's lifespan runs it.
"""

import asyncio
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from app.db.database import AsyncSessionLocal
from app.db.repositories import DocumentRepository, MaintenanceRepository
from app.db.tenant import tenant_scope
from app.guardrails import pii, prompt_guard
from app.log import get_logger
from app.services import limits
from app.services.documents import assessment, citations, extraction
from app.services.documents.classify import classify
from app.services.documents.injection import find_instructions
from app.services.documents.text import DocumentTextError, extract_pages, is_pdf
from app.settings import settings

log = get_logger(__name__)

MAX_ERROR_CHARS = 500
RETRY_HINT = "upload the same file again to retry"
INTERRUPTED = f"parsing was interrupted by a server restart; {RETRY_HINT}"


class ParseError(RuntimeError):
    """A failure whose message is safe to show the client."""


def _today() -> date:
    """Separate so tests can fix the date."""
    return datetime.now(UTC).date()


def _read_file(storage_key: str) -> bytes:
    root = Path(settings.document_storage_dir).resolve()
    path = (root / storage_key).resolve()
    if not path.is_relative_to(root):
        raise ParseError(
            "the document's storage key points outside the storage directory"
        )
    if not path.is_file():
        raise ParseError("the uploaded file is missing from storage")
    return path.read_bytes()


async def analyse(data: bytes, filename: str, today: date) -> dict[str, Any]:
    """
    The whole parse, without the database:
    {"kind", "evidence_tier", "extracted"}. Raises ParseError,
    DocumentTextError or extraction errors.
    """
    if not is_pdf(data):
        return {
            "kind": "other",
            "evidence_tier": None,
            "extracted": {"kind": "other", "reason": "not a PDF; stored, not parsed"},
        }
    raw_pages = await asyncio.to_thread(extract_pages, data)
    kind = classify(raw_pages)
    if kind == "other":
        return {
            "kind": "other",
            "evidence_tier": None,
            "extracted": {
                "kind": "other",
                "page_count": len(raw_pages),
                "reason": "not recognised as a SOC 2 report or an ISO 27001 certificate",
            },
        }

    # Names, emails and phone numbers out before the model reads the pages
    # (ADR 0048); every later step, citations included, sees the same text
    redacted = await asyncio.to_thread(pii.redact_pages, raw_pages)
    pages = redacted.pages

    # A page the classifier flags never reaches the model, and counts as
    # suspicious like a pattern hit: no top tier, and the client sees why
    check = await prompt_guard.ascreen(
        pages, "document", [f"page {n}" for n in range(1, len(pages) + 1)]
    )
    flagged = {int(f.where.split()[-1]) for f in check.findings}
    shown = [
        f"[page {n} left out: possible prompt injection]" if n in flagged else text
        for n, text in enumerate(pages, start=1)
    ]
    result = await extraction.extract(kind, shown, filename)
    fields = citations.verify_all(result["fields"], pages)
    suspicious = find_instructions(pages) + [
        {"page": int(f.where.split()[-1]), "text": f"classifier: {f.excerpt[:80]}"}
        for f in check.findings
    ]
    if kind == "soc2":
        verdict = assessment.assess_soc2(fields, today, suspicious)
    else:
        verdict = assessment.assess_iso27001(fields, today, suspicious)
    return {
        "kind": kind,
        "evidence_tier": verdict["tier"],
        "extracted": {
            "kind": kind,
            "page_count": len(pages),
            "prompt": result["prompt"],
            "truncated": result["truncated"],
            "fields": fields,
            "assessment": verdict,
            "suspicious_instructions": suspicious,
            "pii_redaction": redacted.as_dict(),
            "injection_check": {
                "status": check.status,
                "findings": [f.as_dict() for f in check.findings],
            },
        },
    }


async def _set(document_id: str, **values: Any) -> None:
    async with AsyncSessionLocal() as db:
        doc = await DocumentRepository(db).get(document_id)
        if doc is None:
            return
        for key, value in values.items():
            setattr(doc, key, value)
        await db.commit()


async def parse_document(document_id: str, org_id: str) -> None:
    """
    Parse one of org_id's documents and store the outcome on its row. A
    document id from another org is treated as missing.
    """
    with tenant_scope(org_id):
        async with limits.metering(org_id):  # extraction's model tokens (ADR 0017)
            await _parse(document_id)


async def _parse(document_id: str) -> None:
    try:
        async with AsyncSessionLocal() as db:
            doc = await DocumentRepository(db).get(document_id)
            if doc is None:
                log.warning("documents.parse_missing", document_id=document_id)
                return
            doc.parse_status, doc.parse_error = "parsing", None
            storage_key, filename = doc.storage_key, doc.filename
            await db.commit()

        data = await asyncio.to_thread(_read_file, storage_key)
        timeout = settings.parse_timeout_seconds
        try:
            outcome = await asyncio.wait_for(
                analyse(data, filename, _today()), timeout=timeout
            )
        except TimeoutError:
            # The awaited steps stop here. A pypdf call already running in
            # its thread can't be killed and finishes on its own; its result
            # is dropped.
            raise ParseError(
                f"parsing took longer than {timeout} seconds and was stopped; "
                + RETRY_HINT
            ) from None
        await _set(
            document_id,
            parse_status="parsed",
            parse_error=None,
            kind=outcome["kind"],
            evidence_tier=outcome["evidence_tier"],
            extracted=outcome["extracted"],
        )
        log.info(
            "documents.parsed",
            document_id=document_id,
            kind=outcome["kind"],
            evidence_tier=outcome["evidence_tier"],
        )
    except Exception as e:
        # Known failures carry a message for the client; anything else only
        # its type, so internals and provider responses never reach the UI.
        if isinstance(e, ParseError | DocumentTextError | extraction.ExtractionError):
            message = str(e)
        else:
            message = f"the document couldn't be parsed ({type(e).__name__})"
        log.exception("documents.parse_failed", document_id=document_id)
        try:
            await _set(
                document_id,
                parse_status="failed",
                parse_error=message[:MAX_ERROR_CHARS],
                evidence_tier=None,
            )
        except Exception:
            log.exception(
                "documents.parse_failure_not_recorded", document_id=document_id
            )


async def recover_stuck_documents() -> list[tuple[str, str]]:
    """
    Run once at startup, before requests are served. Every document still
    `parsing` was cut off mid-parse by the last process stopping, possibly by
    whatever stopped it, so it is marked failed (the vendor retries by
    uploading the same file again) rather than parsed again in a loop. Every
    document still `pending` never started: those (id, org_id) pairs are
    returned so the caller parses them now, each in its own org.

    This spans every org, so it uses MaintenanceRepository, not a tenant one.
    """
    async with AsyncSessionLocal() as db:
        maintenance = MaintenanceRepository(db)
        rows = await maintenance.unfinished_documents()
        interrupted = [doc_id for doc_id, _, status in rows if status == "parsing"]
        waiting = [(doc_id, org) for doc_id, org, status in rows if status == "pending"]
        if interrupted:
            await maintenance.fail_interrupted(interrupted, INTERRUPTED)
        await db.commit()
    if rows:
        log.warning(
            "documents.recovered", interrupted=len(interrupted), requeued=len(waiting)
        )
    return waiting


async def parse_all(documents: list[tuple[str, str]]) -> None:
    """Parse (id, org_id) pairs one after another (the startup requeue)."""
    for document_id, org_id in documents:
        await parse_document(document_id, org_id)
