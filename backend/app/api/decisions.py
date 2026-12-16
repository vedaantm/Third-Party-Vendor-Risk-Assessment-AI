# backend/app/api/decisions.py
"""
Approve or reject an evaluation (Phase 1 item 9, ADR 0014)
==========================================================

    GET  /evaluations/{evaluation_id}/decisions   the outcome so far, and
                                                  whether the caller may decide
    POST /evaluations/{evaluation_id}/decisions   record the caller's decision

The rules are in app/services/decisions.py. Recording one needs three
things:

    - the can_approve permission (OpenFGA; approver or org_admin);
    - a recent sign-in: the token's auth_time at most
      STEP_UP_MAX_AGE_SECONDS ago. Older: 401 with
      `WWW-Authenticate: Bearer error="insufficient_user_authentication"`
      (RFC 9470), and the frontend sends the user to sign in again;
    - the separation-of-duties rules, checked with the evaluation row
      locked, so two approvers at the same moment take turns.

Another org's evaluation is a 404, like a missing one.
"""

import time
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import CurrentPrincipal, Principal
from app.authz import AuthorizationUnavailable, get_authorizer, org_object, require
from app.db.database import get_db
from app.db.models import Decision, Evaluation
from app.db.repositories import (
    AuditRepository,
    DecisionRepository,
    EvaluationRepository,
)
from app.log import get_logger
from app.services import decisions as rules
from app.settings import settings

log = get_logger(__name__)

router = APIRouter(tags=["decisions"])

NOT_FOUND = "Evaluation not found"
STEP_UP_NEEDED = "Sign in again to record a decision."


# ── Step-up: a recent sign-in ─────────────────────────────


def signed_in_recently(principal: Principal, now: float | None = None) -> bool:
    if principal.auth_time is None:
        return False  # no proof of when: treated as too long ago
    age = (now if now is not None else time.time()) - principal.auth_time
    # A little clock skew is fine; a sign-in "from the future" is not
    return -30 <= age <= settings.step_up_max_age_seconds


async def require_recent_sign_in(principal: CurrentPrincipal) -> Principal:
    if not signed_in_recently(principal):
        log.info("decisions.step_up_required")
        raise HTTPException(
            status_code=401,
            detail=STEP_UP_NEEDED,
            headers={
                "WWW-Authenticate": (
                    'Bearer error="insufficient_user_authentication", '
                    f'error_description="{STEP_UP_NEEDED}", '
                    f'max_age="{settings.step_up_max_age_seconds}"'
                )
            },
        )
    return principal


RecentPrincipal = Annotated[Principal, Depends(require_recent_sign_in)]
DB = Annotated[AsyncSession, Depends(get_db)]


# ── Responses ─────────────────────────────────────────────


def _decision_out(d: Decision) -> dict:
    return {
        "decision": d.decision,
        "decided_by": d.decided_by,
        "decided_by_name": d.decided_by_name,
        "reason": d.reason,
        "created_at": d.created_at.isoformat(),
    }


def _state(evaluation: Evaluation, decisions: list[Decision]) -> dict:
    return {
        "evaluation_id": evaluation.evaluation_id,
        "ai_recommendation": evaluation.recommendation,
        "required_approvals": rules.required_approvals(evaluation.recommendation),
        "outcome": rules.outcome(evaluation.recommendation, decisions),
        "decisions": [_decision_out(d) for d in decisions],
    }


async def _can_approve(principal: Principal) -> bool:
    try:
        return await get_authorizer().check(
            principal, "can_approve", org_object(principal.org_id)
        )
    except AuthorizationUnavailable:
        return False  # the UI just won't offer it; POST checks again and 503s


# ── Routes ────────────────────────────────────────────────


@router.get(
    "/evaluations/{evaluation_id}/decisions", dependencies=[require("can_view")]
)
async def get_decisions(evaluation_id: str, principal: CurrentPrincipal, db: DB):
    evaluation = await EvaluationRepository(db).get(evaluation_id)
    if evaluation is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    decisions = await DecisionRepository(db).for_evaluation(evaluation_id)
    refusal = rules.may_decide(
        user_id=principal.user_id,
        run_by=evaluation.run_by,
        ai_recommendation=evaluation.recommendation,
        decisions=decisions,
    )
    if refusal is None and not await _can_approve(principal):
        refusal = rules.Refusal(403, "Only approvers can decide on evaluations.")
    return {
        **_state(evaluation, decisions),
        # For the UI only: POST checks everything again
        "you": {
            "can_decide": refusal is None,
            "why_not": refusal.detail if refusal else None,
            "reason_required": rules.required_approvals(evaluation.recommendation) > 1,
        },
    }


class DecisionIn(BaseModel):
    decision: Literal["approve", "reject"]
    reason: str | None = Field(default=None, max_length=4000)


@router.post(
    "/evaluations/{evaluation_id}/decisions",
    status_code=201,
    dependencies=[require("can_approve")],
)
async def record_decision(
    evaluation_id: str,
    body: DecisionIn,
    principal: RecentPrincipal,
    db: DB,
):
    evaluation = await EvaluationRepository(db).get_for_decision(evaluation_id)
    if evaluation is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    decisions_repo = DecisionRepository(db)
    decisions = await decisions_repo.for_evaluation(evaluation_id)
    reason = body.reason.strip() if body.reason and body.reason.strip() else None
    refusal = rules.may_decide(
        user_id=principal.user_id,
        run_by=evaluation.run_by,
        ai_recommendation=evaluation.recommendation,
        decisions=decisions,
        decision=body.decision,
        reason=reason,
    )
    if refusal is not None:
        log.info(
            "decisions.refused", status=refusal.status, evaluation_id=evaluation_id
        )
        raise HTTPException(status_code=refusal.status, detail=refusal.detail)

    decision = decisions_repo.add(
        Decision(
            evaluation_id=evaluation_id,
            decided_by=principal.user_id,
            decided_by_name=principal.display_name,
            decision=body.decision,
            reason=reason,
            ai_recommendation=evaluation.recommendation,
        )
    )
    try:
        await db.flush()
    except IntegrityError:
        # The unique (evaluation, approver) constraint: a double submit
        raise HTTPException(status_code=409, detail=rules.ALREADY_DECIDED) from None
    decisions.append(decision)
    state = _state(evaluation, decisions)
    # Same transaction: the decision and its audit entry commit together
    await AuditRepository(db).record(
        actor=principal.user_id,
        action="decision.recorded",
        target_type="evaluation",
        target_id=evaluation_id,
        details={
            "decision": body.decision,
            "reason": reason,
            "ai_recommendation": evaluation.recommendation,
            "outcome": state["outcome"],
        },
    )
    log.info(
        "decisions.recorded",
        evaluation_id=evaluation_id,
        decision=body.decision,
        outcome=state["outcome"],
    )
    return state
