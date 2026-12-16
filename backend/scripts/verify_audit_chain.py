# backend/scripts/verify_audit_chain.py
"""
Check every org's audit chain (Phase 1 item 11, ADR 0016). Runs nightly
(the `audit-verify` Compose service), or by hand:

    cd backend && uv run python -m scripts.verify_audit_chain

It connects as the app (DATABASE_URL) and reads each org's chain inside
that org, like a request would; only the list of orgs comes through a
narrow SECURITY DEFINER function (migration 0008). It changes nothing.

Exit code 0 when every chain is intact, 1 when any is broken: each broken
chain is logged as `audit.chain_broken` (level error) with the org, the
first event that doesn't fit and why. Point alerting at that event.
"""

import asyncio
import sys
from collections.abc import Callable
from typing import Any

from app.db import tenant
from app.db.database import AsyncSessionLocal
from app.db.repositories import AuditRepository, orgs_with_audit_events
from app.log import get_logger
from app.services import audit

log = get_logger("scripts.verify_audit_chain")


async def check_all(
    sessions: Callable[[], Any] = AsyncSessionLocal,
) -> dict[str, audit.Verdict]:
    async with sessions() as session:
        orgs = await orgs_with_audit_events(session)
    verdicts = {}
    for org in orgs:
        with tenant.tenant_scope(org):
            async with sessions() as session:
                verdicts[org] = audit.verify(await AuditRepository(session).chain())
    return verdicts


def report(verdicts: dict[str, audit.Verdict]) -> int:
    broken = 0
    for org, verdict in verdicts.items():
        if verdict.intact:
            log.info("audit.chain_intact", org_id=org, events=verdict.events)
        else:
            broken += 1
            log.error(
                "audit.chain_broken",
                org_id=org,
                events=verdict.events,
                broken_at=verdict.broken_at,
                problem=verdict.problem,
            )
    log.info("audit.verified", orgs=len(verdicts), broken=broken)
    return 1 if broken else 0


def main() -> int:
    return report(asyncio.run(check_all()))


if __name__ == "__main__":
    sys.exit(main())
