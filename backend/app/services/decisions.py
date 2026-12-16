# backend/app/services/decisions.py
"""
Separation of duties on evaluation decisions (Phase 1 item 9, ADR 0014)
=======================================================================

Plain rules, no database: the route loads the evaluation and its decisions
(with the evaluation row locked), asks may_decide(), and stores the result.

    - The user who ran an evaluation can never decide on it.
    - Approving over an AI REJECT (an override) needs two different
      approvers, each giving a reason. Every other outcome needs one.
    - One decision per approver per evaluation.
    - Once the outcome is reached, it is final: to revisit a vendor, run
      a new evaluation.

The outcome follows from the decisions so far:

    any reject                        -> rejected
    approvals >= required approvals   -> approved
    some approvals, not enough        -> awaiting_second_approval
    none                              -> pending
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

Outcome = Literal["pending", "awaiting_second_approval", "approved", "rejected"]
FINAL: frozenset[str] = frozenset({"approved", "rejected"})

OVERRIDE_APPROVALS = 2


class _Decision(Protocol):
    decided_by: str
    decision: str


def required_approvals(ai_recommendation: str | None) -> int:
    """Two to approve over an AI REJECT; one otherwise."""
    return OVERRIDE_APPROVALS if ai_recommendation == "REJECT" else 1


def outcome(ai_recommendation: str | None, decisions: Sequence[_Decision]) -> Outcome:
    if any(d.decision == "reject" for d in decisions):
        return "rejected"
    approvals = len({d.decided_by for d in decisions if d.decision == "approve"})
    if approvals >= required_approvals(ai_recommendation):
        return "approved"
    if approvals:
        return "awaiting_second_approval"
    return "pending"


@dataclass(frozen=True)
class Refusal:
    status: int  # HTTP status
    detail: str


NO_RUNNER = (
    "Who ran this evaluation wasn't recorded, so separation of duties can't "
    "be checked. Run the evaluation again to decide on it."
)
OWN_EVALUATION = "You ran this evaluation, so someone else must decide on it."
ALREADY_DECIDED = "You've already recorded a decision on this evaluation."
FINAL_ALREADY = (
    "This evaluation's decision is final. Run a new evaluation to revisit the vendor."
)
REASON_NEEDED = "Approving a vendor the AI recommended rejecting needs a reason."


def may_decide(
    *,
    user_id: str,
    run_by: str | None,
    ai_recommendation: str | None,
    decisions: Sequence[_Decision],
    decision: str | None = None,
    reason: str | None = None,
) -> Refusal | None:
    """
    Why user_id may not record `decision` (approve / reject), or None if
    they may. With decision=None, whether they may decide at all (the UI's
    question).
    """
    if run_by is None:
        return Refusal(409, NO_RUNNER)
    if user_id == run_by:
        return Refusal(403, OWN_EVALUATION)
    if outcome(ai_recommendation, decisions) in FINAL:
        return Refusal(409, FINAL_ALREADY)
    if any(d.decided_by == user_id for d in decisions):
        return Refusal(409, ALREADY_DECIDED)
    if (
        decision == "approve"
        and ai_recommendation == "REJECT"
        and not (reason and reason.strip())
    ):
        return Refusal(422, REASON_NEEDED)
    return None
