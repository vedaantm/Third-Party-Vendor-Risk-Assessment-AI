# backend/app/api/audit.py
"""
The org's audit log (Phase 1 item 11, ADR 0016)
===============================================

    GET /audit-events          newest first; ?before_seq= for the next page
    GET /audit-events/verify   recompute the org's whole chain

Both need can_export_audit (auditor, org_admin). Events are written by the
actions themselves (app/services/audit.py lists them); there is no route
to add, change or remove one.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.authz import require
from app.db.database import get_db
from app.db.models import AuditEvent
from app.db.repositories import AuditRepository
from app.log import get_logger
from app.services import audit

log = get_logger(__name__)

router = APIRouter(tags=["audit"])
DB = Annotated[AsyncSession, Depends(get_db)]
EXPORT = [require("can_export_audit")]


def _out(event: AuditEvent) -> dict:
    return {
        "seq": event.seq,
        "actor": event.actor,
        "action": event.action,
        "target_type": event.target_type,
        "target_id": event.target_id,
        "details": event.details,
        "created_at": audit._timestamp(event.created_at),
        "prev_hash": event.prev_hash,
        "hash": event.hash,
    }


@router.get("/audit-events", dependencies=EXPORT)
async def list_audit_events(
    db: DB,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    before_seq: Annotated[int | None, Query(ge=1)] = None,
):
    events = await AuditRepository(db).newest_first(limit=limit, before_seq=before_seq)
    oldest = events[-1].seq if events else None
    return {
        "events": [_out(e) for e in events],
        "next_before_seq": oldest if oldest is not None and oldest > 1 else None,
    }


@router.get("/audit-events/verify", dependencies=EXPORT)
async def verify_audit_chain(db: DB):
    verdict = audit.verify(await AuditRepository(db).chain())
    if not verdict.intact:
        log.error(
            "audit.chain_broken", broken_at=verdict.broken_at, problem=verdict.problem
        )
    return {
        "intact": verdict.intact,
        "events": verdict.events,
        "broken_at": verdict.broken_at,
        "problem": verdict.problem,
    }
