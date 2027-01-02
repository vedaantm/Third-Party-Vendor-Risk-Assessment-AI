# backend/scripts/blobs_to_storage.py

"""
Move the large JSON of rows saved before ADR 0051 into object storage:
each finished job's result and each evaluation's agent outputs. Each is
written to storage first and only then taken out of its row, so a run
cut short loses nothing, and running it again moves only what is left.

    python -m scripts.blobs_to_storage        (make blobs-to-storage)

Runs as the app (DATABASE_URL), inside each org in turn, like the RAG
backfill (scripts/backfill_evaluation_embeddings.py): row-level security
and an explicit org filter hold every read and write to that org.
"""

import asyncio
import sys
from collections.abc import Callable
from typing import Any

from sqlalchemy import null, select, update

from app.db import tenant
from app.db.database import AsyncSessionLocal
from app.db.models import Evaluation, Job
from app.db.repositories import orgs_with_audit_events
from app.log import get_logger
from app.services import blobs

log = get_logger("scripts.blobs_to_storage")

BATCH = 50


async def _jobs(db: Any, org: str) -> int:
    rows = (
        (
            await db.execute(
                select(Job)
                .where(
                    Job.org_id == org, Job.result.is_not(None), Job.result_key.is_(None)
                )
                .limit(BATCH)
            )
        )
        .scalars()
        .all()
    )
    for job in rows:
        key = await blobs.save(blobs.job_result_key(org, job.job_id), job.result)
        # updated_at kept: the job itself did not change
        await db.execute(
            update(Job)
            .where(Job.job_id == job.job_id, Job.org_id == org)
            .values(result_key=key, result=null(), updated_at=Job.updated_at)
        )
    await db.commit()
    return len(rows)


async def _evaluations(db: Any, org: str) -> int:
    rows = (
        (
            await db.execute(
                select(Evaluation)
                .where(
                    Evaluation.org_id == org,
                    Evaluation.agent_outputs.is_not(None),
                    Evaluation.agent_outputs_key.is_(None),
                )
                .limit(BATCH)
            )
        )
        .scalars()
        .all()
    )
    for row in rows:
        row.agent_outputs_key = await blobs.save(
            blobs.agent_outputs_key(org, row.evaluation_id), row.agent_outputs
        )
        row.agent_outputs = null()  # SQL NULL, not a JSON null
    await db.commit()
    return len(rows)


async def move(sessions: Callable[[], Any] = AsyncSessionLocal) -> dict[str, int]:
    async with sessions() as db:
        orgs = await orgs_with_audit_events(db)
    moved = {"jobs": 0, "evaluations": 0}
    for org in orgs:
        with tenant.tenant_scope(org):
            for kind, step in (("jobs", _jobs), ("evaluations", _evaluations)):
                while True:
                    async with sessions() as db:
                        n = await step(db, org)
                    moved[kind] += n
                    if n < BATCH:
                        break
    log.info("blobs.moved", orgs=len(orgs), **moved)
    return moved


def main() -> int:
    try:
        moved = asyncio.run(move())
    except Exception as e:
        log.exception("blobs.move_failed")
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(
        f"moved to object storage: {moved['jobs']} job results, "
        f"{moved['evaluations']} evaluations' agent outputs"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
