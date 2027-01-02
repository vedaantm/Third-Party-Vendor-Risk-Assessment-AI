# backend/app/services/job_status.py

"""
What a client is told about one job: GET /jobs/{id} returns it, and
GET /jobs/{id}/events streams it each time it changes (ADR 0051).
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.repositories import JobRepository
from app.services import blobs
from app.settings import settings
from app.workflows import client as workflow_client

FINISHED = ("complete", "failed")


async def snapshot(db: AsyncSession, job_id: str) -> dict[str, Any] | None:
    """The job as the API shows it; None if it doesn't exist in this org."""
    job = await JobRepository(db).get(job_id)
    if job is None:
        return None

    if job.status == "complete":
        return job.to_complete_dict(
            await blobs.column_or_blob(job.result, job.result_key)
        )

    if job.status == "failed":
        return {**job.to_status_dict(), "error": job.error}

    # pending or running: while a workflow runs, its own progress is the
    # live figure (ADR 0049)
    status = job.to_status_dict()
    if settings.workflow_engine == "temporal":
        live = await workflow_client.progress(job_id)
        if live:
            status.update(
                current_step=live["current_step"],
                progress=max(live["progress"], job.progress or 0),
            )
    return status
