"""
EvaluateVendorWorkflow on Temporal's test server (ADR 0049), over the same
faked collectors and agents as test_api's pipeline tests.

The test server is a local binary: TEMPORAL_TEST_SERVER names one, else
the SDK downloads it once into backend/.temporal (CI caches that folder).
"""

import asyncio
import os
import uuid
from pathlib import Path

import pytest
import test_api
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from app.api import routes
from app.db.models import Evaluation, Job
from app.orchestrator import sources
from app.services.companies import identity
from app.settings import settings
from app.workflows import activities
from app.workflows import client as workflow_client
from app.workflows.workflow import EvaluateVendorWorkflow

# test_api's fixtures and helpers: the same fakes as its pipeline tests
Session = test_api.Session
pipeline = test_api.pipeline
pipeline_calls = test_api.pipeline_calls
CLIENT_PROFILE, ORG = test_api.CLIENT_PROFILE, test_api.ORG
add_rows, call, fetch = test_api.add_rows, test_api.call, test_api.fetch
with_blobs = test_api.with_blobs

DOWNLOADS = Path(__file__).resolve().parents[1] / ".temporal"


async def _environment() -> WorkflowEnvironment:
    existing = os.environ.get("TEMPORAL_TEST_SERVER")
    if existing:
        return await WorkflowEnvironment.start_time_skipping(
            test_server_existing_path=existing
        )
    DOWNLOADS.mkdir(exist_ok=True)
    return await WorkflowEnvironment.start_time_skipping(
        download_dest_dir=str(DOWNLOADS)
    )


def _run_workflow(Session, job_id="job-wf"):
    """The workflow for one job on a worker in this process; (the job row, its result)."""
    company = identity.unlisted("Okta")
    add_rows(
        Session,
        Job(org_id=ORG, job_id=job_id, vendor_name=company.name, status="pending"),
    )
    inp = routes._workflow_input(
        job_id,
        company,
        dict(CLIENT_PROFILE),
        {},
        f"eval-{job_id}",
        ORG,
        "runner-sub",
        None,
    )

    async def go():
        env = await _environment()
        try:
            queue = f"test-{uuid.uuid4()}"
            async with Worker(
                env.client,
                task_queue=queue,
                workflows=[EvaluateVendorWorkflow],
                activities=list(activities.ACTIVITIES.values()),
            ):
                return await env.client.execute_workflow(
                    EvaluateVendorWorkflow.run, inp, id=job_id, task_queue=queue
                )
        finally:
            await env.shutdown()

    result = asyncio.run(go())
    [job] = fetch(Session, Job, job_id=job_id)
    return with_blobs(job), result


def test_the_workflow_runs_the_evaluation_to_a_saved_result(pipeline):
    job, result = _run_workflow(pipeline.Session)
    assert (job.status, job.progress, job.current_step) == ("complete", 100, "Done")
    assert result["recommendation"] == "APPROVE" == job.result["recommendation"]
    [row] = fetch(pipeline.Session, Evaluation, evaluation_id="eval-job-wf")
    assert (row.org_id, row.run_by) == (ORG, "runner-sub")
    assert set(pipeline.agent_states) == {
        "financial",
        "compliance",
        "operational",
        "reputation",
        "strategic",
    }


def test_a_step_that_dies_is_retried_without_repeating_finished_steps(
    pipeline, monkeypatch
):
    """A worker lost mid-step: the step runs again, the steps before it don't."""
    runs = {"financials": 0, "discover": 0}
    real_financials = sources.scrape_vendor_financials

    def financials(vendor):
        runs["financials"] += 1
        return real_financials(vendor)

    async def discover(vendor):
        runs["discover"] += 1
        if runs["discover"] == 1:
            raise ConnectionResetError("worker lost")
        return dict(pipeline.discovered)

    monkeypatch.setattr(sources, "scrape_vendor_financials", financials)
    monkeypatch.setattr(sources, "discover_certifications", discover)
    job, _ = _run_workflow(pipeline.Session, job_id="job-retry")
    assert job.status == "complete"
    assert runs == {"financials": 1, "discover": 2}


def test_a_failing_step_marks_the_job_failed_with_a_readable_reason(
    pipeline, monkeypatch
):
    def boom(vendor):
        raise ValueError("no such ticker")

    monkeypatch.setattr(sources, "scrape_vendor_financials", boom)
    with pytest.raises(Exception, match="Workflow execution failed"):
        _run_workflow(pipeline.Session, job_id="job-fail")
    [job] = fetch(pipeline.Session, Job, job_id="job-fail")
    assert job.status == "failed"
    assert (
        job.error
        == "Unexpected error (ValueError). The details are in the server logs."
    )


# ── The API with WORKFLOW_ENGINE=temporal ─────────────────────────────────────


def _body(**overrides):
    return {
        "vendor_name": "Okta",
        "company_id": "unlisted",
        "client_profile": CLIENT_PROFILE,
        **overrides,
    }


def test_evaluate_starts_the_workflow_and_returns_its_id(
    Session, monkeypatch, pipeline_calls
):
    started = []

    async def start(inp):
        started.append(inp)
        return inp["job_id"]

    monkeypatch.setattr(settings, "workflow_engine", "temporal")
    monkeypatch.setattr(workflow_client, "start", start)
    r = call("POST", "/api/v1/evaluate", json=_body())
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["workflow_id"] == body["job_id"] == started[0]["job_id"]
    assert started[0]["org_id"] == ORG  # from the token, never the body
    assert pipeline_calls == []  # nothing runs in the API process


def test_evaluate_without_a_workflow_server_is_503_and_the_job_failed(
    Session, monkeypatch
):
    async def start(inp):
        raise workflow_client.Unavailable("connection refused")

    monkeypatch.setattr(settings, "workflow_engine", "temporal")
    monkeypatch.setattr(workflow_client, "start", start)
    r = call("POST", "/api/v1/evaluate", json=_body())
    assert r.status_code == 503 and r.headers["retry-after"] == "30"
    [job] = fetch(Session, Job)
    assert job.status == "failed" and "workflow server" in job.error


def test_a_running_jobs_progress_comes_from_its_workflow(Session, monkeypatch):
    async def progress(workflow_id):
        return {"current_step": "Running the five analysis agents", "progress": 40}

    monkeypatch.setattr(settings, "workflow_engine", "temporal")
    monkeypatch.setattr(workflow_client, "progress", progress)
    add_rows(
        Session,
        Job(
            org_id=ORG,
            job_id="job-live",
            vendor_name="Okta",
            status="running",
            current_step="Starting evaluation",
            progress=2,
        ),
    )
    body = call("GET", "/api/v1/jobs/job-live").json()
    assert (body["current_step"], body["progress"]) == (
        "Running the five analysis agents",
        40,
    )
