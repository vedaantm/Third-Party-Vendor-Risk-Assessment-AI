# backend/app/api/questionnaires.py
"""
The vendor security questionnaire (Phase 5 item 1, ADR 0052)
============================================================

Vendor side (an invite link or a vendor contact, app/api/engagements.py):
    GET /portal/questionnaire           the questions, and the answers so far
    PUT /portal/questionnaire/answers   save some answers (status "answered")

Client side (signed in):
    GET   /engagements/{id}/questionnaire
    PATCH /engagements/{id}/questionnaire/answers/{question_id}
          {"action": "accept"} or {"action": "edit", "answer": ..., "comment": ...}

The questions and the shape of an answer are one JSON Schema
(app/services/questionnaire.py); both sides are validated against it. A
suggested answer comes from a parsed document, with the document, page and
quote it rests on. Accepted and edited answers are the client's review and
are final for the vendor (409). Every save and every review is audited.
"""

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.engagements import NOT_FOUND, Portal, _aware, _engagement_or_404
from app.auth import CurrentPrincipal
from app.authz import require
from app.db.database import get_db
from app.db.models import QuestionnaireAnswer, VendorDocument
from app.db.repositories import AnswerRepository, AuditRepository, DocumentRepository
from app.log import get_logger
from app.services import questionnaire

client_router = APIRouter()
portal_router = APIRouter()
log = get_logger(__name__)

DB = Annotated[AsyncSession, Depends(get_db)]


def _answer_dict(
    row: QuestionnaireAnswer | None, docs: dict[str, VendorDocument], *, client: bool
) -> dict[str, Any]:
    if row is None:
        return {"status": "unanswered", "answer": None, "comment": "", "source": None}
    value = row.value if isinstance(row.value, dict) else {}
    source = None
    if row.source_document_id is not None:
        doc = docs.get(row.source_document_id)
        source = {
            "document_id": row.source_document_id,
            "filename": doc.filename if doc else None,
            "page": row.source_page,
            "quote": row.source_quote,
        }
    out: dict[str, Any] = {
        "status": row.status,
        "answer": value.get("answer"),
        "comment": value.get("comment") or "",
        "source": source,
        "locked": row.status in questionnaire.REVIEWED,
        "updated_at": _aware(row.updated_at).isoformat(),
    }
    if client:
        out["confidence"] = row.confidence
        out["reviewed_by"] = row.reviewed_by
        out["reviewed_at"] = (
            _aware(row.reviewed_at).isoformat() if row.reviewed_at else None
        )
    return out


async def _view(db: AsyncSession, engagement_id: str, *, client: bool) -> dict:
    rows = await AnswerRepository(db).for_engagement(engagement_id)
    docs = {d.id: d for d in await DocumentRepository(db).for_engagement(engagement_id)}
    answers = {
        qid: _answer_dict(rows.get(qid), docs, client=client)
        for qid in questionnaire.question_ids()
    }
    counts: dict[str, int] = {}
    for a in answers.values():
        counts[a["status"]] = counts.get(a["status"], 0) + 1
    return {
        "questionnaire": questionnaire.definition(),
        "answers": answers,
        "progress": {"total": len(answers), **counts},
    }


# ─── Vendor side ──────────────────────────────────────────────────────────────


@portal_router.get("/portal/questionnaire")
async def vendor_questionnaire(caller: Portal, db: DB):
    return await _view(db, caller.engagement.id, client=False)


class VendorAnswers(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Checked against the JSON Schema, not here: one contract for both sides
    answers: dict[str, Any]


@portal_router.put("/portal/questionnaire/answers")
async def save_vendor_answers(body: VendorAnswers, caller: Portal, db: DB):
    """
    Save any number of answers; the rest are left as they are. Confirming
    a suggestion with the same answer keeps its source; a different answer
    drops it (the document no longer backs it). 409 if any of them was
    already reviewed by the client, and then nothing is saved.
    """
    try:
        valid = questionnaire.validate(body.answers)
    except questionnaire.InvalidAnswers as e:
        raise HTTPException(status_code=422, detail=e.problems) from None
    eng = caller.engagement
    answers = AnswerRepository(db)
    rows = await answers.for_engagement(eng.id)
    locked = sorted(
        qid
        for qid in valid
        if rows.get(qid) is not None and rows[qid].status in questionnaire.REVIEWED
    )
    if locked:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "The client has already reviewed these",
                "questions": locked,
            },
        )
    changed = []
    for qid, value in valid.items():
        row = rows.get(qid)
        if row is None:
            row = answers.add(
                QuestionnaireAnswer(engagement_id=eng.id, question_id=qid)
            )
            rows[qid] = row
        elif row.status == "answered" and row.value == value:
            continue
        previous = row.value if isinstance(row.value, dict) else {}
        if previous.get("answer") != value["answer"]:
            row.source_document_id = row.source_page = row.source_quote = None
            row.confidence = None
        row.value = value
        row.status = "answered"
        changed.append(qid)
    if changed:
        await AuditRepository(db).record(
            actor=caller.actor,
            action="questionnaire.answered",
            target_type="engagement",
            target_id=eng.id,
            details={"questions": changed},
        )
    await db.commit()
    log.info("questionnaire.answered", engagement_id=eng.id, questions=len(changed))
    return {**(await _view(db, eng.id, client=False)), "saved": changed}


# ─── Client side ──────────────────────────────────────────────────────────────


@client_router.get(
    "/engagements/{engagement_id}/questionnaire", dependencies=[require("can_view")]
)
async def client_questionnaire(engagement_id: str, db: DB):
    eng = await _engagement_or_404(db, engagement_id)
    return await _view(db, eng.id, client=True)


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["accept", "edit"]
    answer: Literal["yes", "no", "not_applicable"] | None = None
    comment: str = Field(default="", max_length=2000)


@client_router.patch(
    "/engagements/{engagement_id}/questionnaire/answers/{question_id}",
    dependencies=[require("can_run")],
)
async def review_answer(
    engagement_id: str,
    question_id: str,
    body: Review,
    principal: CurrentPrincipal,
    db: DB,
):
    """
    accept: the suggested or answered value, as it is (409 if there is
    none). edit: the client's own answer, which replaces it. Both record
    who and when, and are audited with the value before.
    """
    eng = await _engagement_or_404(db, engagement_id)
    if question_id not in questionnaire.question_ids():
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    answers = AnswerRepository(db)
    row = (await answers.for_engagement(eng.id)).get(question_id)
    before = (
        dict(row.value) if row is not None and isinstance(row.value, dict) else None
    )
    before_status = row.status if row is not None else "unanswered"
    if body.action == "accept":
        if row is None or before is None or row.status not in ("suggested", "answered"):
            raise HTTPException(
                status_code=409,
                detail="There is no suggested or vendor answer to accept",
            )
        row.status = "accepted"
    else:
        if body.answer is None:
            raise HTTPException(status_code=422, detail="edit needs an answer")
        value = questionnaire.validate(
            {question_id: {"answer": body.answer, "comment": body.comment}}
        )[question_id]
        if row is None:
            row = answers.add(
                QuestionnaireAnswer(engagement_id=eng.id, question_id=question_id)
            )
        if before is None or before.get("answer") != value["answer"]:
            row.source_document_id = row.source_page = row.source_quote = None
            row.confidence = None
        row.value = value
        row.status = "edited"
    row.reviewed_by = principal.user_id
    row.reviewed_at = datetime.now(UTC)
    await AuditRepository(db).record(
        actor=principal.user_id,
        action=f"questionnaire.answer_{'accepted' if body.action == 'accept' else 'edited'}",
        target_type="engagement",
        target_id=eng.id,
        details={
            "question_id": question_id,
            "before": before,
            "before_status": before_status,
            "after": row.value,
        },
    )
    await db.commit()
    docs = {d.id: d for d in await DocumentRepository(db).for_engagement(eng.id)}
    return {"question_id": question_id, **_answer_dict(row, docs, client=True)}
