"""
Phase 4 items 9–11 (ADR 0051): live progress over server-sent events
(app/api/job_events.py), safe retries with Idempotency-Key
(app/services/idempotency.py), large results in object storage
(app/services/blobs.py), the audit chain head and the connection pool.
The endpoint tests reuse test_api's app, database and pipeline recorder.
"""

import asyncio
import json
from datetime import UTC, datetime

import httpx
import pytest
import test_api
from auth_tokens import ORG, OTHER_ORG, bearer
from conftest import install_fake_redis
from sqlalchemy import event, select, text, update

from app.api import job_events, probes
from app.db import database, tenant
from app.db.models import AuditChainHead, AuditEvent, Evaluation, Job
from app.db.repositories import AuditRepository
from app.services import audit, blobs, evaluation_jobs, idempotency, job_status, limits
from app.settings import settings
from scripts import blobs_to_storage

Session = test_api.Session
pipeline_calls = test_api.pipeline_calls
add_rows, call, fetch = test_api.add_rows, test_api.call, test_api.fetch
app = test_api.app
BODY = test_api.EVALUATE_BODY


@pytest.fixture(autouse=True)
def fast_ticks(monkeypatch):
    monkeypatch.setattr(job_events, "TICK_SECONDS", 0.01)


def events(text: str) -> list[dict]:
    return [
        json.loads(line[len("data: ") :])
        for line in text.splitlines()
        if line.startswith("data: ")
    ]


# ── GET /jobs/{id}/events ─────────────────────────────────


def test_a_finished_job_is_sent_once_and_the_stream_ends(Session):
    add_rows(
        Session,
        Job(
            job_id="job-f",
            org_id=ORG,
            vendor_name="Okta",
            status="failed",
            progress=15,
            error="boom",
        ),
    )
    resp = call("GET", "/api/v1/jobs/job-f/events")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.headers["x-accel-buffering"] == "no"
    assert resp.text.startswith("retry: 3000\n\n")
    assert events(resp.text) == [call("GET", "/api/v1/jobs/job-f").json()]


def test_each_change_is_sent_until_the_job_completes(Session, monkeypatch):
    add_rows(
        Session,
        Job(
            job_id="job-l",
            org_id=ORG,
            vendor_name="Okta",
            status="running",
            progress=10,
            current_step="Collecting",
        ),
    )
    # The job moves on while the stream is open: on the 3rd and 5th reads
    moves = {
        3: {"progress": 50, "current_step": "Agents"},
        5: {
            "status": "complete",
            "progress": 100,
            "result": {"recommendation": "REVIEW"},
        },
    }
    reads = 0
    real = job_status.snapshot

    async def snapshot(db, job_id):
        nonlocal reads
        reads += 1
        if reads in moves:
            await db.execute(
                update(Job).where(Job.job_id == job_id).values(**moves[reads])
            )
            await db.commit()
        return await real(db, job_id)

    monkeypatch.setattr(job_status, "snapshot", snapshot)
    sent = events(call("GET", "/api/v1/jobs/job-l/events").text)
    # Nothing for the reads with no change
    assert [e["progress"] for e in sent] == [10, 50, 100]
    assert sent[-1]["result"] == {"recommendation": "REVIEW"}


def test_another_orgs_job_is_404_before_any_stream(Session):
    add_rows(
        Session, Job(job_id="job-o", org_id=ORG, vendor_name="Okta", status="running")
    )
    resp = call("GET", "/api/v1/jobs/job-o/events", headers=bearer(org_id=OTHER_ORG))
    assert resp.status_code == 404
    assert call("GET", "/api/v1/jobs/nope/events").status_code == 404


def test_a_draining_process_ends_the_stream_for_the_client_to_reconnect(
    Session, monkeypatch
):
    add_rows(
        Session, Job(job_id="job-d", org_id=ORG, vendor_name="Okta", status="running")
    )
    monkeypatch.setattr(probes, "_draining", True)
    assert len(events(call("GET", "/api/v1/jobs/job-d/events").text)) == 1


# ── POST /evaluate with Idempotency-Key ───────────────────


def post_all(monkeypatch, *requests, redis=True):
    """(body, key, token claims) each, in one event loop with one fake Redis."""

    async def go():
        if redis:
            install_fake_redis(monkeypatch)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            out = []
            for body, key, claims in requests:
                headers = bearer(**claims) | ({"Idempotency-Key": key} if key else {})
                out.append(await c.post("/api/v1/evaluate", json=body, headers=headers))
            return out

    return asyncio.run(go())


def test_a_repeat_with_the_same_key_returns_the_first_job(
    Session, pipeline_calls, monkeypatch
):
    first, again = post_all(monkeypatch, (BODY, "k-1", {}), (BODY, "k-1", {}))
    assert first.status_code == again.status_code == 202
    assert again.json() == first.json()
    assert again.headers["idempotent-replayed"] == "true"
    assert len(fetch(Session, Job)) == 1 and len(pipeline_calls) == 1


def test_keys_are_per_user_and_a_new_key_is_a_new_job(
    Session, pipeline_calls, monkeypatch
):
    a, b, c = post_all(
        monkeypatch,
        (BODY, "k-1", {}),
        (BODY, "k-1", {"sub": "someone-else"}),
        (BODY, "k-2", {}),
    )
    assert len({a.json()["job_id"], b.json()["job_id"], c.json()["job_id"]}) == 3
    assert "idempotent-replayed" not in b.headers


def test_the_same_key_with_another_body_is_refused(Session, monkeypatch):
    other = {**BODY, "vendor_name": "Okta Inc"}
    first, reused = post_all(monkeypatch, (BODY, "k-1", {}), (other, "k-1", {}))
    assert first.status_code == 202
    assert reused.status_code == 422 and "different request" in reused.json()["detail"]


def test_a_malformed_key_is_400(Session, monkeypatch):
    [resp] = post_all(monkeypatch, (BODY, "has space", {}))
    assert resp.status_code == 400


def test_a_refused_request_frees_its_key(Session, pipeline_calls, monkeypatch):
    verdicts = [limits.Verdict(False, 30, "over the hourly limit"), limits.ALLOWED]

    async def check(org_id):
        return verdicts.pop(0)

    monkeypatch.setattr(limits, "check_evaluation", check)
    refused, retried = post_all(monkeypatch, (BODY, "k-1", {}), (BODY, "k-1", {}))
    assert refused.status_code == 429
    assert retried.status_code == 202 and "idempotent-replayed" not in retried.headers


def test_without_redis_the_request_still_runs(Session, pipeline_calls, monkeypatch):
    first, again = post_all(
        monkeypatch, (BODY, "k-1", {}), (BODY, "k-1", {}), redis=False
    )
    assert first.status_code == again.status_code == 202
    assert len(pipeline_calls) == 2  # unguarded, and logged: not refused


def test_a_key_still_being_accepted_is_409(monkeypatch):
    async def go():
        install_fake_redis(monkeypatch)
        claim = await idempotency.begin(ORG, "u", "k", "h")
        assert isinstance(claim, idempotency.Claim)
        with pytest.raises(idempotency.InProgress):
            await idempotency.begin(ORG, "u", "k", "h")
        # Only the claim's holder completes it
        await idempotency.complete(
            idempotency.Claim(claim.redis_key, "h", "not-the-token"), 202, {}
        )
        with pytest.raises(idempotency.InProgress):
            await idempotency.begin(ORG, "u", "k", "h")
        await idempotency.complete(claim, 202, {"job_id": "j"})
        assert await idempotency.begin(ORG, "u", "k", "h") == idempotency.Replay(
            202, {"job_id": "j"}
        )

    asyncio.run(go())


# ── Large results in object storage ───────────────────────


def test_persist_keeps_the_large_json_in_storage_and_the_api_reads_it(
    Session, monkeypatch
):
    async def no_rag(*args, **kwargs):
        return None

    monkeypatch.setattr(evaluation_jobs, "store_evaluation", no_rag)
    add_rows(
        Session, Job(job_id="job-b", org_id=ORG, vendor_name="Okta", status="running")
    )
    outputs = {"financial": {"score": 7.0, "explanation": "x" * 5000}}
    response = {"recommendation": "REVIEW", "prompt_hash": "h", "model_id": "m"}

    async def go():
        with tenant.tenant_scope(ORG):
            async with database.AsyncSessionLocal() as db:
                await evaluation_jobs.persist(
                    db,
                    job_id="job-b",
                    evaluation_id="eval-b",
                    run_by="u",
                    vendor_name="Okta",
                    client_profile=test_api.CLIENT_PROFILE,
                    weights={},
                    vendor_identity={},
                    agent_results=outputs,
                    meta={},
                    response=response,
                    org_id=ORG,
                )

    monkeypatch.setattr(
        database, "AsyncSessionLocal", test_api.activities.AsyncSessionLocal
    )
    asyncio.run(go())
    [job] = fetch(Session, Job, job_id="job-b")
    [row] = fetch(Session, Evaluation, evaluation_id="eval-b")
    assert job.result is None and job.result_key == blobs.job_result_key(ORG, "job-b")
    assert row.agent_outputs is None and row.agent_outputs_key.startswith(
        f"blobs/{ORG}/"
    )
    assert call("GET", "/api/v1/jobs/job-b").json()["result"] == response
    report = call("GET", "/api/v1/evaluations/eval-b/report").json()
    assert report["agent_breakdown"]["financial"]["score"] == 7.0


def test_old_rows_are_moved_to_storage_and_read_the_same(Session):
    add_rows(
        Session,
        Job(
            job_id="job-old",
            org_id=ORG,
            vendor_name="Okta",
            status="complete",
            result={"recommendation": "APPROVE"},
        ),
        Evaluation(
            evaluation_id="eval-old",
            org_id=ORG,
            vendor_name="Okta",
            company_name="Acme",
            agent_outputs={"financial": {"score": 8.0}},
        ),
    )

    async def audit_event():
        with tenant.tenant_scope(ORG):
            async with Session() as db:
                await AuditRepository(db).record(
                    actor="u", action="evaluation.requested"
                )
                await db.commit()

    asyncio.run(audit_event())  # how the script finds the org
    before = call("GET", "/api/v1/jobs/job-old").json()
    assert asyncio.run(blobs_to_storage.move(Session)) == {"jobs": 1, "evaluations": 1}
    assert call("GET", "/api/v1/jobs/job-old").json() == before
    assert (
        call("GET", "/api/v1/evaluations/eval-old/report").json()["agent_breakdown"][
            "financial"
        ]["score"]
        == 8.0
    )
    assert asyncio.run(blobs_to_storage.move(Session)) == {"jobs": 0, "evaluations": 0}


# ── The audit chain's head ────────────────────────────────


def test_each_append_moves_the_head_and_a_moved_head_refuses_the_append(Session):
    async def go():
        with tenant.tenant_scope(ORG):
            async with Session() as db:
                repo = AuditRepository(db)
                await repo.record(actor="u", action="evaluation.requested")
                second = await repo.record(actor="u", action="evaluation.requested")
                await db.commit()
                head = (await db.execute(select(AuditChainHead))).scalar_one()
                assert (head.seq, head.hash) == (2, second.hash)
                assert audit.verify(await repo.chain()).intact

                # Someone else appends between this append's read of the head
                # and its move of it: this append must not commit
                def someone_else_appends(state):
                    if state.is_update and "audit_chain_heads" in str(state.statement):
                        state.session.connection().execute(
                            text("UPDATE audit_chain_heads SET seq = seq + 1")
                        )

                event.listen(db.sync_session, "do_orm_execute", someone_else_appends)
                with pytest.raises(RuntimeError, match="moved"):
                    await repo.record(actor="u", action="evaluation.requested")

    asyncio.run(go())


def test_a_chain_from_before_heads_continues_from_its_last_event(Session):
    async def go():
        with tenant.tenant_scope(ORG):
            async with Session() as db:
                repo = AuditRepository(db)
                first = await repo.record(actor="u", action="evaluation.requested")
                await db.flush()
                await db.execute(AuditChainHead.__table__.delete())
                nxt = await repo.record(actor="u", action="evaluation.requested")
                assert (nxt.seq, nxt.prev_hash) == (2, first.hash)
                await db.commit()
                assert [e.seq for e in await repo.chain()] == [1, 2]

    asyncio.run(go())


# ── Postgres: audit_events by month ───────────────────────


def test_audit_events_are_partitioned_by_month_and_caught_months_move_in(rls_urls):
    from conftest import make_sessionmaker

    from app.db import partitions, rls

    owner_url, app_url = rls_urls

    async def go():
        engine, Owner = await make_sessionmaker(owner_url)
        app_engine, _ = await make_sessionmaker(app_url)
        try:
            async with Owner() as db:
                kind = (
                    await db.execute(
                        text(
                            "SELECT relkind::text FROM pg_class WHERE relname = 'audit_events'"
                        )
                    )
                ).scalar()
                names = await partitions.ensure(db)
                # An event past the partitions made so far lands in the default
                db.add(
                    AuditEvent(
                        org_id=ORG,
                        seq=1,
                        actor="u",
                        action="api_key.created",
                        details={},
                        created_at=datetime(2031, 6, 15, tzinfo=UTC),
                        prev_hash="0" * 64,
                        hash="1" * 64,
                    )
                )
                await db.commit()
                await db.execute(text("SELECT vendoriq_audit_partition('2031-06-01')"))
                await db.commit()
                where = (
                    await db.execute(
                        text(
                            "SELECT tableoid::regclass::text FROM audit_events WHERE seq = 1"
                        )
                    )
                ).scalar()
            # The app role can't reach a partition around row-level security
            assert await rls.problems(app_engine) == []
            return kind, names, where
        finally:
            await engine.dispose()
            await app_engine.dispose()

    kind, names, where = asyncio.run(go())
    assert kind == "p"
    # 13 months and the default
    assert "audit_events_default" in names and len(names) >= 14
    assert where == "audit_events_2031_06"


# ── The connection pool ───────────────────────────────────


def test_a_worker_gets_one_connection_per_step(monkeypatch):
    from pydantic import SecretStr

    before = database.engine
    monkeypatch.setattr(
        settings, "database_url", SecretStr("postgresql+asyncpg://u:p@127.0.0.1:1/x")
    )
    try:
        asyncio.run(database.use_pool_size(12))
        assert database.engine is not before
        assert database.engine.pool.size() == 12
        assert database.AsyncSessionLocal.kw["bind"] is database.engine
        replaced = database.engine
        # Never a smaller pool than the setting
        asyncio.run(database.use_pool_size(settings.database_pool_size))
        assert database.engine is replaced
    finally:
        asyncio.run(database.engine.dispose())
        database.engine = before
        database.AsyncSessionLocal.configure(bind=before)
