"""
API endpoints and the background evaluation pipeline.

The app runs in-process through httpx's ASGI transport (no server, no
lifespan). get_db and the pipeline's AsyncSessionLocal point at a temporary
SQLite database. In endpoint tests the background pipeline is replaced by a
recorder; pipeline tests call the real function with every external
dependency (scrapers, cert discovery, agents, RAG, sleeps) faked.
"""

import asyncio
import io
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import groq
import httpx
import pytest
import vendors
from sqlalchemy import select

import main_api
from auth_tokens import ORG, OTHER_ORG, bearer
from app.agents.base_agent import AgentOutputError
from app.api import routes
from app.services import evaluation_jobs
from app.workflows import activities
from app.orchestrator import pipeline as pipeline_module
from app.orchestrator import sources
from app.services import rag_service
from app.services.cache import cert_cache_key
from app.services.companies import identity
from app.db.database import get_db
from app.db.models import CertCache, Evaluation, Job
from app.log import configure_logging, get_logger
from app.settings import settings
from conftest import install_fake_redis, make_sessionmaker

app = main_api.app
REAL_PIPELINE = routes._run_evaluation_pipeline

CLIENT_PROFILE = {
    "company_name": "Acme Manufacturing Corp", "industry": "Manufacturing",
    "contract_value": 5_000_000, "contract_years": 3, "risk_appetite": "medium",
    "priorities": ["cloud infrastructure"], "dealbreakers": ["active OFAC sanctions"],
    "nice_to_have": ["ISO27001 certified"],
}
# "unlisted": the tests here are not about which company (test_vendor_identity.py is)
EVALUATE_BODY = {"vendor_name": "Okta", "company_id": "unlisted", "client_profile": CLIENT_PROFILE}


# ── Fixtures ──────────────────────────────────────────────

@pytest.fixture
def Session(db_url, monkeypatch):
    yield from _session(db_url, monkeypatch)


@pytest.fixture(params=["sqlite", "postgres"])
def AnySession(request, db_url, monkeypatch):
    """Session on SQLite, and on Postgres when TEST_POSTGRES_URL is set
    (make test-postgres): the org filter compares a native uuid column there,
    and the app runs as its own role under row-level security (ADR 0012),
    while the test's own setup and reads run as the owner."""
    if request.param == "sqlite":
        yield from _session(db_url, monkeypatch)
        return
    owner_url, app_url = request.getfixturevalue("rls_urls")
    yield from _session(app_url, monkeypatch, inspect_url=owner_url)


def _session(db_url, monkeypatch, *, inspect_url=None):
    engine, AppSession = asyncio.run(make_sessionmaker(db_url))
    inspect_engine, Session = (
        asyncio.run(make_sessionmaker(inspect_url)) if inspect_url else (engine, AppSession)
    )

    async def override_get_db():
        async with AppSession() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides[get_db] = override_get_db
    monkeypatch.setattr(activities, "AsyncSessionLocal", AppSession)
    yield Session
    app.dependency_overrides.clear()
    asyncio.run(engine.dispose())
    if inspect_engine is not engine:
        asyncio.run(inspect_engine.dispose())


@pytest.fixture(autouse=True)
def pipeline_calls(monkeypatch):
    """Endpoint tests must never run the real pipeline in the background."""
    calls = []

    async def record(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(routes, "_run_evaluation_pipeline", record)
    return calls


def call(method, url, *, signed_in=True, **kwargs):
    """A request as a signed-in user (a test token), unless signed_in=False."""
    if signed_in:
        kwargs["headers"] = {**bearer(), **kwargs.get("headers", {})}

    async def go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.request(method, url, **kwargs)
    return asyncio.run(go())


def add_rows(Session, *rows):
    async def go():
        async with Session() as s:
            s.add_all(rows)
            await s.commit()
    asyncio.run(go())


def fetch(Session, model, **where):
    async def go():
        async with Session() as s:
            stmt = select(model).filter_by(**where)
            return (await s.execute(stmt)).scalars().all()
    return asyncio.run(go())


def ts(minutes_ago):
    return datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)


# ── Root and health ───────────────────────────────────────

def test_root():
    body = call("GET", "/").json()
    assert body["status"] == "running" and body["docs"] == "/docs"


def test_basic_health():
    assert call("GET", "/health").json() == {"status": "ok"}


def test_full_health_with_redis_down(Session):
    body = call("GET", "/api/v1/health").json()
    assert body["status"] == "ok"
    assert body["database"] == "healthy"
    assert body["redis"]["status"] == "unavailable"


def test_full_health_with_redis_up(Session, monkeypatch):
    import fakeredis

    class FakeRedisWithInfo(fakeredis.FakeAsyncRedis):
        async def info(self, section=None):
            return {"redis_version": "7.2.4"}

    async def go():
        install_fake_redis(monkeypatch, FakeRedisWithInfo(decode_responses=True))
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            return (await c.get("/api/v1/health")).json()
    assert asyncio.run(go())["redis"]["status"] == "healthy"


def test_full_health_reports_database_error():
    class BrokenSession:
        async def execute(self, *args, **kwargs):
            raise ConnectionError("db unreachable")

    async def broken_db():
        yield BrokenSession()

    app.dependency_overrides[get_db] = broken_db
    try:
        body = call("GET", "/api/v1/health").json()
    finally:
        app.dependency_overrides.clear()
    assert body["database"].startswith("error:") and "db unreachable" in body["database"]


# ── POST /evaluate ────────────────────────────────────────

def test_evaluate_returns_202_creates_pending_job_and_queues_pipeline(Session, pipeline_calls):
    resp = call("POST", "/api/v1/evaluate", json=EVALUATE_BODY)
    assert resp.status_code == 202
    body = resp.json()
    assert body["status"] == "pending"
    assert body["poll_url"] == f"/api/v1/jobs/{body['job_id']}"

    [job] = fetch(Session, Job, job_id=body["job_id"])
    assert (job.status, job.progress, job.vendor_name) == ("pending", 0, "Okta")
    assert job.org_id == ORG                                # from the token

    [queued] = pipeline_calls
    assert queued["job_id"] == body["job_id"]
    assert queued["evaluation_id"] == body["evaluation_id"]
    assert queued["org_id"] == ORG
    assert queued["client_profile"] == CLIENT_PROFILE
    assert queued["weights"]["financial"] == 0.30          # defaults applied


def test_evaluate_passes_custom_weights(Session, pipeline_calls):
    weights = {"financial": 0.2, "compliance": 0.4, "operational": 0.2,
               "reputation": 0.1, "strategic": 0.1}
    call("POST", "/api/v1/evaluate", json={**EVALUATE_BODY, "weights": weights})
    assert pipeline_calls[0]["weights"] == weights


@pytest.mark.parametrize("body", [
    {"vendor_name": "Okta"},                                                   # no client_profile
    {"client_profile": CLIENT_PROFILE},                                        # no vendor_name
    {**EVALUATE_BODY, "client_profile": {**CLIENT_PROFILE, "contract_value": "lots"}},
    {**EVALUATE_BODY, "client_profile": {k: v for k, v in CLIENT_PROFILE.items() if k != "priorities"}},
])
def test_evaluate_rejects_invalid_body(Session, pipeline_calls, body):
    assert call("POST", "/api/v1/evaluate", json=body).status_code == 422
    assert pipeline_calls == []


VALID_WEIGHTS = {"financial": 0.30, "compliance": 0.25, "operational": 0.20,
                 "reputation": 0.10, "strategic": 0.15}


def post_weights(weights):
    return call("POST", "/api/v1/evaluate", json={**EVALUATE_BODY, "weights": weights})


def test_evaluate_accepts_weights_with_float_rounding(Session, pipeline_calls):
    # 0.30 + 0.25 + 0.20 + 0.10 + 0.15 == 1.0000000000000002 in floating point
    assert post_weights(VALID_WEIGHTS).status_code == 202
    assert post_weights({**VALID_WEIGHTS, "financial": 0.3004, "strategic": 0.15}).status_code == 202


def test_evaluate_accepts_zero_weight_for_an_agent(Session):
    weights = {"financial": 0.5, "compliance": 0.5, "operational": 0.0,
               "reputation": 0.0, "strategic": 0.0}
    assert post_weights(weights).status_code == 202


def test_evaluate_rejects_negative_weights(Session, pipeline_calls):
    weights = {"financial": -1.0, "compliance": 1.0, "operational": 0.5,
               "reputation": 0.25, "strategic": 0.25}
    resp = post_weights(weights)
    assert resp.status_code == 422
    assert "finite and >= 0" in resp.text
    assert pipeline_calls == []


@pytest.mark.parametrize("scale", [0.9, 5.0, 0.0])
def test_evaluate_rejects_weights_not_summing_to_one(Session, scale):
    weights = {k: scale for k in VALID_WEIGHTS}
    resp = post_weights(weights)
    assert resp.status_code == 422
    assert "must sum to 1.0" in resp.text


def test_evaluate_rejects_unknown_weight_keys(Session):
    weights = {"finance": 0.3, "compliance": 0.25, "operational": 0.2,
               "reputation": 0.1, "strategic": 0.15}
    resp = post_weights(weights)
    assert resp.status_code == 422
    assert "finance" in resp.text and "financial" in resp.text


def test_evaluate_rejects_missing_weight_keys(Session):
    weights = {"financial": 0.5, "compliance": 0.5}
    resp = post_weights(weights)
    assert resp.status_code == 422
    assert "missing" in resp.text


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity"])
def test_evaluate_rejects_non_finite_weights_with_clean_422(Session, pipeline_calls, bad):
    # Not valid JSON, but Python's parser accepts it. The error body echoes
    # the input, so it must stay serialisable (was a 500 before the handler).
    import json as _json
    body = ('{"vendor_name": "Okta", "client_profile": %s, "weights": {"financial": %s, '
            '"compliance": 0.25, "operational": 0.2, "reputation": 0.1, "strategic": 0.15}}')
    resp = call("POST", "/api/v1/evaluate", content=body % (_json.dumps(CLIENT_PROFILE), bad),
                headers={"Content-Type": "application/json"})
    assert resp.status_code == 422
    assert "finite and >= 0" in resp.text
    assert pipeline_calls == []


def validation_errors(**body):
    """A real RequestValidationError built from the request model."""
    from fastapi.exceptions import RequestValidationError
    from pydantic import ValidationError
    try:
        routes.EvaluateRequest.model_validate(body)
    except ValidationError as e:
        return RequestValidationError(e.errors())
    raise AssertionError("body unexpectedly valid")


FINITE_INVALID_BODIES = [
    {"vendor_name": "Okta"},                                                  # missing field
    {**EVALUATE_BODY, "client_profile": {**CLIENT_PROFILE, "contract_years": "x"}},  # bad type
    {**EVALUATE_BODY, "weights": {"finance": 1.0}},                           # weights validator
    {**EVALUATE_BODY, "weights": {k: -0.2 for k in VALID_WEIGHTS}},
]


@pytest.mark.parametrize("body", FINITE_INVALID_BODIES)
def test_422_handler_is_byte_identical_to_fastapi_default_for_finite_input(body):
    from fastapi.exception_handlers import request_validation_exception_handler as default
    exc = validation_errors(**body)
    ours = asyncio.run(main_api.validation_exception_handler(None, exc))
    theirs = asyncio.run(default(None, exc))
    assert ours.status_code == theirs.status_code == 422
    assert ours.body == theirs.body


def test_422_handler_only_differs_for_non_finite_numbers():
    from fastapi.exception_handlers import request_validation_exception_handler as default
    exc = validation_errors(**{**EVALUATE_BODY, "weights": {**VALID_WEIGHTS, "financial": float("nan")}})
    with pytest.raises(ValueError, match="not JSON compliant"):
        asyncio.run(default(None, exc))          # FastAPI's default can't render it
    ours = asyncio.run(main_api.validation_exception_handler(None, exc))
    assert ours.status_code == 422 and b'"nan"' in ours.body


def test_json_safe_leaves_everything_but_non_finite_floats_alone():
    value = {"a": [1, 2.5, "NaN", None, True, {"b": -0.0}], "c": "inf"}
    assert main_api._json_safe(value) == value
    assert main_api._json_safe({"x": [float("inf"), float("-inf"), float("nan")]}) == \
        {"x": ["inf", "-inf", "nan"]}


def test_only_request_validation_errors_use_the_custom_handler():
    from fastapi.exceptions import RequestValidationError
    custom = {exc for exc, handler in app.exception_handlers.items()
              if handler is main_api.validation_exception_handler}
    assert custom == {RequestValidationError}


def test_standard_validation_errors_keep_fastapi_shape(Session):
    detail = call("POST", "/api/v1/evaluate", json={"vendor_name": "Okta"}).json()["detail"]
    assert detail[0]["loc"] == ["body", "client_profile"]
    assert detail[0]["type"] == "missing"


# ── GET /jobs/{id} and /jobs ──────────────────────────────

def test_job_status_pending_has_no_result(Session):
    add_rows(Session, Job(org_id=ORG, job_id="job-1", vendor_name="Okta", status="running",
                          current_step="Running financial analysis agent...", progress=40))
    body = call("GET", "/api/v1/jobs/job-1").json()
    assert (body["status"], body["progress"]) == ("running", 40)
    assert "result" not in body and "error" not in body


def test_job_status_complete_includes_result(Session):
    add_rows(Session, Job(org_id=ORG, job_id="job-2", vendor_name="Okta", status="complete",
                          progress=100, result={"recommendation": "REVIEW"}))
    assert call("GET", "/api/v1/jobs/job-2").json()["result"] == {"recommendation": "REVIEW"}


def test_job_status_failed_includes_error(Session):
    add_rows(Session, Job(org_id=ORG, job_id="job-3", vendor_name="Okta", status="failed",
                          error="RuntimeError: boom"))
    body = call("GET", "/api/v1/jobs/job-3").json()
    assert body["error"] == "RuntimeError: boom" and "result" not in body


def test_job_status_unknown_is_404(Session):
    assert call("GET", "/api/v1/jobs/job-nope").status_code == 404


def test_list_jobs_newest_first_with_limit(Session):
    add_rows(Session, *[Job(org_id=ORG, job_id=f"job-{i}", vendor_name=f"V{i}", created_at=ts(10 - i))
                        for i in range(5)])
    jobs = call("GET", "/api/v1/jobs", params={"limit": 3}).json()["jobs"]
    assert [j["job_id"] for j in jobs] == ["job-4", "job-3", "job-2"]
    assert all("result" not in j for j in jobs)


@pytest.mark.parametrize("path", ["/api/v1/jobs", "/api/v1/evaluations"])
@pytest.mark.parametrize("limit, status", [(1_000_000, 422), (101, 422), (0, 422),
                                           (-5, 422), (100, 200), (1, 200)])
def test_list_endpoints_bound_limit(Session, path, limit, status):
    assert call("GET", path, params={"limit": limit}).status_code == status


# ── /evaluations ──────────────────────────────────────────

def evaluation(eval_id, minutes_ago, org_id=ORG, **extra):
    return Evaluation(
        org_id=org_id, evaluation_id=eval_id, vendor_name="Okta", company_name="Acme",
        financial_score=80, compliance_score=70, composite_score=75, risk_score=74,
        fit_score=72, confidence=0.9, recommendation="REVIEW", red_flags=["[X] y"],
        final_explanation="summary", weights={"financial": 0.3},
        created_at=ts(minutes_ago), **extra,
    )


def test_list_evaluations_newest_first_with_limit(Session):
    add_rows(Session, evaluation("eval-old", 30), evaluation("eval-new", 1), evaluation("eval-mid", 10))
    evals = call("GET", "/api/v1/evaluations", params={"limit": 2}).json()["evaluations"]
    assert [e["evaluation_id"] for e in evals] == ["eval-new", "eval-mid"]
    assert evals[0]["scores"]["composite"] == 75


def test_get_evaluation(Session):
    add_rows(Session, evaluation("eval-1", 1))
    body = call("GET", "/api/v1/evaluations/eval-1").json()
    assert body["recommendation"] == "REVIEW" and body["red_flags"] == ["[X] y"]


def test_get_evaluation_404(Session):
    assert call("GET", "/api/v1/evaluations/eval-missing").status_code == 404


def test_report_includes_agent_breakdown_and_not_run(Session):
    outputs = {"financial": {"score": 80, "confidence": 0.9, "explanation": "ok",
                             "reasoning": "r", "evidence": ["e"], "red_flags": []},
               "compliance": None}
    add_rows(Session, evaluation("eval-r", 1, agent_outputs=outputs))
    body = call("GET", "/api/v1/evaluations/eval-r/report").json()
    assert body["evaluated_for"] == "Acme"
    assert body["agent_breakdown"]["financial"]["reasoning"] == "r"
    for name in ("compliance", "operational", "reputation", "strategic"):
        assert body["agent_breakdown"][name] == {"status": "not run"}
    assert body["weights_used"] == {"financial": 0.3}


def test_evaluation_and_report_say_which_prompts_and_models_produced_them(Session):
    outputs = {"financial": {"score": 80, "confidence": 0.9, "explanation": "ok",
                             "reasoning": "r", "evidence": [], "red_flags": [],
                             "model": "openai/gpt-oss-120b",
                             "prompts": ["financial_system.v1", "agent_analysis.v1"]}}
    add_rows(Session, evaluation("eval-p", 1, agent_outputs=outputs,
                                 prompt_hash="ab" * 32, model_id="openai/gpt-oss-120b"))
    summary = call("GET", "/api/v1/evaluations/eval-p").json()
    assert (summary["prompt_hash"], summary["model_id"]) == ("ab" * 32, "openai/gpt-oss-120b")
    report = call("GET", "/api/v1/evaluations/eval-p/report").json()
    assert (report["prompt_hash"], report["model_id"]) == ("ab" * 32, "openai/gpt-oss-120b")
    financial = report["agent_breakdown"]["financial"]
    assert financial["model"] == "openai/gpt-oss-120b"
    assert financial["prompts"] == ["financial_system.v1", "agent_analysis.v1"]


def test_an_evaluation_from_before_provenance_shows_none(Session):
    add_rows(Session, evaluation("eval-old-p", 1))
    summary = call("GET", "/api/v1/evaluations/eval-old-p").json()
    assert summary["prompt_hash"] is None and summary["model_id"] is None


def test_report_404(Session):
    assert call("GET", "/api/v1/evaluations/eval-missing/report").status_code == 404


# ── Tenant isolation (Phase 1 item 5) ─────────────────────
# Every row belongs to one org, taken from the token. Another org's record is
# 404 with the same body as one that doesn't exist, so a probe can't tell them
# apart; lists show only the caller's org.

def as_other_org():
    return {"headers": bearer(org_id=OTHER_ORG)}


@pytest.fixture
def two_orgs(AnySession):
    Session = AnySession
    add_rows(Session,
             Job(org_id=ORG, job_id="job-ours", vendor_name="Okta", status="complete",
                 progress=100, result={"recommendation": "REVIEW"}, created_at=ts(5)),
             Job(org_id=OTHER_ORG, job_id="job-theirs", vendor_name="Globex",
                 status="running", created_at=ts(1)),
             evaluation("eval-ours", 5),
             evaluation("eval-theirs", 1, org_id=OTHER_ORG))


@pytest.mark.parametrize("path", [
    "/api/v1/jobs/job-ours",
    "/api/v1/evaluations/eval-ours",
    "/api/v1/evaluations/eval-ours/report",
])
def test_another_orgs_record_is_404_like_a_missing_one(two_orgs, path):
    assert call("GET", path).status_code == 200                  # the owner sees it
    theirs = call("GET", path, **as_other_org())
    missing = call("GET", path.replace("-ours", "-missing"), **as_other_org())
    assert theirs.status_code == missing.status_code == 404
    assert theirs.json() == missing.json()


@pytest.mark.parametrize("path, key, id_key, ours, theirs", [
    ("/api/v1/jobs", "jobs", "job_id", "job-ours", "job-theirs"),
    ("/api/v1/evaluations", "evaluations", "evaluation_id", "eval-ours", "eval-theirs"),
])
def test_lists_show_only_the_callers_org(two_orgs, path, key, id_key, ours, theirs):
    # The other org's row is newer, so an unscoped list would put it first
    assert [r[id_key] for r in call("GET", path).json()[key]] == [ours]
    assert [r[id_key] for r in call("GET", path, **as_other_org()).json()[key]] == [theirs]


def test_an_org_with_no_rows_sees_empty_lists(two_orgs):
    third = {"headers": bearer(org_id="0c000000-0000-4000-8000-00000000000c")}
    assert call("GET", "/api/v1/jobs", **third).json() == {"jobs": []}
    assert call("GET", "/api/v1/evaluations", **third).json() == {"evaluations": []}


def test_a_job_started_by_one_org_is_404_to_another(AnySession):
    job_id = call("POST", "/api/v1/evaluate", json=EVALUATE_BODY).json()["job_id"]
    assert call("GET", f"/api/v1/jobs/{job_id}").status_code == 200
    assert call("GET", f"/api/v1/jobs/{job_id}", **as_other_org()).status_code == 404


def test_org_id_in_the_body_is_ignored(AnySession, pipeline_calls):
    body = {**EVALUATE_BODY, "org_id": OTHER_ORG}
    job_id = call("POST", "/api/v1/evaluate", json=body).json()["job_id"]
    [job] = fetch(AnySession, Job, job_id=job_id)
    assert job.org_id == ORG and pipeline_calls[0]["org_id"] == ORG


def test_new_ids_are_random_uuids(Session):
    import uuid
    first = call("POST", "/api/v1/evaluate", json=EVALUATE_BODY).json()
    second = call("POST", "/api/v1/evaluate", json=EVALUATE_BODY).json()
    for body in (first, second):
        for key in ("job_id", "evaluation_id"):
            assert str(uuid.UUID(body[key])) == body[key]
            assert uuid.UUID(body[key]).version == 4
    assert first["job_id"] != second["job_id"]
    assert first["evaluation_id"] != second["evaluation_id"]


def test_rows_with_legacy_ids_still_resolve(Session):
    # Rows from before the switch keep "job-…"/"eval-…" ids
    add_rows(Session, Job(org_id=ORG, job_id="job-0123456789ab", vendor_name="Okta"),
             evaluation("eval-01234567", 1))
    assert call("GET", "/api/v1/jobs/job-0123456789ab").status_code == 200
    assert call("GET", "/api/v1/evaluations/eval-01234567").status_code == 200


# ── /companies/search: tests/test_companies.py (ADR 0023) ──

# ── /rag/stats ────────────────────────────────────────────

def test_rag_stats_uses_test_chroma_and_reports_counts():
    body = call("GET", "/api/v1/rag/stats").json()
    assert body["status"] == "ok"
    assert "vendorrisk-test-chroma" in body["chroma_path"]   # never the real chroma_db
    assert body["industry_benchmarks"] == 5 and body["compliance_requirements"] == 3


# The guard is tested by calling it directly with the real path — no test
# ever opens backend/chroma_db, even to prove that it can't.

def test_chroma_guard_refuses_real_store_under_pytest():
    from app.services.rag_service import REAL_CHROMA_DIR, _guard_chroma_path
    for path in (str(REAL_CHROMA_DIR), str(REAL_CHROMA_DIR / "sub"), f"{REAL_CHROMA_DIR}/../chroma_db"):
        with pytest.raises(RuntimeError, match="Refusing to open the real ChromaDB"):
            _guard_chroma_path(path, under_pytest=True)


def test_chroma_guard_allows_other_paths_and_production(tmp_path):
    from app.services.rag_service import REAL_CHROMA_DIR, _guard_chroma_path
    _guard_chroma_path(str(tmp_path / "chroma"), under_pytest=True)
    _guard_chroma_path(str(REAL_CHROMA_DIR.parent / "chroma_db_backup"), under_pytest=True)
    _guard_chroma_path(str(REAL_CHROMA_DIR), under_pytest=False)


# ── Stuck jobs after restart ──────────────────────────────

@pytest.mark.xfail(strict=True, reason=(
    "Gap (main_api.py lifespan / routes.py job architecture): pipelines run "
    "as in-process BackgroundTasks, so a restart mid-evaluation leaves the "
    "job 'running' forever and clients poll indefinitely. Desired: startup "
    "marks stale pending/running jobs as failed."
))
def test_stale_running_jobs_are_failed_on_startup(Session, db_url, monkeypatch):
    add_rows(Session, Job(org_id=ORG, job_id="job-stuck", vendor_name="Okta", status="running",
                          progress=54, created_at=ts(120), updated_at=ts(120)))

    async def restart():
        from sqlalchemy.ext.asyncio import create_async_engine
        from sqlalchemy.pool import NullPool
        monkeypatch.setattr(main_api, "engine", create_async_engine(db_url, poolclass=NullPool))
        async with main_api.lifespan(app):
            pass
    asyncio.run(restart())
    [job] = fetch(Session, Job, job_id="job-stuck")
    assert job.status == "failed"


# ══════════════════════════════════════════════════════════
# Background pipeline (_run_evaluation_pipeline)
# ══════════════════════════════════════════════════════════

def agent_output(score=85.0, confidence=0.97, **extra):
    return {"score": score, "confidence": confidence, "explanation": "ok",
            "evidence": [], "red_flags": [], "reasoning": "r", **extra}


DISCOVERED = {
    "certifications_found": ["SOC2_Type2", "FedRAMP"],
    "certification_evidence_tiers": {"SOC2_Type2": "VERIFIED_REGISTRY", "FedRAMP": "VERIFIED_REGISTRY"},
    "regulatory_frameworks_disclosed": ["GDPR"], "evidence": ["10-K"],
    "sources_checked": ["EDGAR"], "edgar_cik": "0001660134",
}


@pytest.fixture
def pipeline(Session, monkeypatch):
    """Fakes every external dependency of the real pipeline."""
    fx = SimpleNamespace(
        Session=Session, sleeps=[], stored=[], rag_calls=[], discover_calls=0, agent_states={},
        financial={"industry": "Software", "ebitda": 2e9, "revenue_growth": 12.0,
                   "years_in_operation": 15, "gross_margin": 75.0},
        compliance={"ofac_status": "clear", "ofac_clear": True, "ofac_matches": [],
                    "news_red_flags": [], "recent_news": []},
        discovered=dict(DISCOVERED),
        agents={name: agent_output() for name in
                ("financial", "compliance", "operational", "reputation", "strategic")},
        rag_context="",
    )

    async def sleep(seconds):
        fx.sleeps.append(seconds)

    async def discover(vendor):
        fx.discover_calls += 1
        fx.discovered_for = vendor
        return fx.discovered

    def make_agent(name):
        async def agent(state):
            fx.agent_states[name] = {k: v for k, v in state.items()}
            result = fx.agents[name]
            if isinstance(result, Exception):
                raise result
            return dict(result)
        return agent

    monkeypatch.setattr(sources, "scrape_vendor_financials", lambda vendor: dict(fx.financial))
    monkeypatch.setattr(sources, "scrape_vendor_compliance",
                        lambda name, industry=None: dict(fx.compliance, industry=industry))
    monkeypatch.setattr(sources, "discover_certifications", discover)
    def retrieve(**kw):
        fx.rag_calls.append(kw)
        return fx.rag_context

    monkeypatch.setattr(rag_service, "retrieve_context", retrieve)
    monkeypatch.setattr(evaluation_jobs, "store_evaluation",
                        lambda eid, data, *, org_id: fx.stored.append((eid, data, org_id)))
    for name in fx.agents:
        monkeypatch.setattr(pipeline_module, f"run_{name}_agent", make_agent(name))

    def run(job_id="job-p", vendor="Okta", weights=None, run_by="runner-sub", hold=None,
            company=None):
        company = company or identity.unlisted(vendor)
        add_rows(Session, Job(org_id=ORG, job_id=job_id, vendor_name=company.name, status="pending"))
        asyncio.run(REAL_PIPELINE(
            job_id=job_id, vendor=company, client_profile=dict(CLIENT_PROFILE),
            weights=weights or {}, evaluation_id=f"eval-{job_id}", org_id=ORG,
            run_by=run_by, hold=hold,
        ))
        [job] = fetch(Session, Job, job_id=job_id)
        return job

    fx.run = run
    return fx


def test_pipeline_happy_path(pipeline):
    job = pipeline.run()
    assert (job.status, job.progress, job.current_step) == ("complete", 100, "Done")
    result = job.result
    assert result["recommendation"] == "APPROVE"
    assert result["agent_scores"] == {name: 85.0 for name in pipeline.agents}
    assert result["certifications_found"] == ["SOC2_Type2", "FedRAMP"]
    assert result["ofac_status"] == "clear" and result["unavailable_agents"] == []
    assert result["industry"] == "Software"

    [row] = fetch(pipeline.Session, Evaluation, evaluation_id="eval-job-p")
    assert (row.recommendation, row.financial_score) == ("APPROVE", 85.0)
    assert row.org_id == ORG                    # the org that started the job
    assert row.run_by == "runner-sub"           # who started it (ADR 0014)
    assert pipeline.stored[0][0] == "eval-job-p"
    assert pipeline.stored[0][2] == ORG         # the RAG copy is tagged too
    assert {c["org_id"] for c in pipeline.rag_calls} == {ORG}   # and RAG reads are scoped
    assert len(pipeline.rag_calls) == 5         # one per agent


def test_pipeline_runs_the_agents_capacity_is_secured_for(pipeline):
    from app.services import evaluation_capacity

    pipeline.run()
    assert set(pipeline.agent_states) == set(evaluation_capacity.AGENTS)


def test_pipeline_result_is_visible_through_jobs_endpoint(pipeline):
    pipeline.run(job_id="job-api")
    body = call("GET", "/api/v1/jobs/job-api").json()
    assert body["status"] == "complete" and body["result"]["recommendation"] == "APPROVE"


def test_pipeline_failed_agent_is_recorded_as_unavailable(pipeline):
    pipeline.agents["operational"] = RuntimeError("model returned garbage")
    job = pipeline.run()
    assert job.status == "complete"
    assert job.result["agent_scores"]["operational"] is None
    assert job.result["unavailable_agents"] == ["operational"]
    assert job.result["recommendation"] == "REVIEW"


def test_pipeline_ofac_match_rejects_even_if_compliance_agent_fails(pipeline):
    pipeline.compliance.update(ofac_status="match", ofac_clear=False,
                               ofac_matches=["OKTA BAD [SDGT] (SDN #1)"])
    pipeline.agents["compliance"] = RuntimeError("compliance agent down")
    job = pipeline.run()
    assert job.result["recommendation"] == "REJECT"
    assert job.result["ofac_matches"] == ["OKTA BAD [SDGT] (SDN #1)"]


def test_pipeline_unknown_ofac_status_reaches_agents_as_none(pipeline):
    pipeline.compliance.update(ofac_status="unavailable", ofac_clear=None)
    job = pipeline.run()
    assert job.result["recommendation"] == "REVIEW"
    rep = pipeline.agent_states["reputation"]["reputation_data"]
    assert rep["ofac_status"] == "unavailable" and rep["ofac_clear"] is None


def test_pipeline_exception_marks_job_failed(pipeline, monkeypatch):
    def boom(name):
        raise RuntimeError("yfinance exploded")
    monkeypatch.setattr(sources, "scrape_vendor_financials", boom)
    job = pipeline.run()
    assert job.status == "failed"
    # The job says what kind of failure it was; the details stay in the log
    assert job.error == "Unexpected error (RuntimeError). The details are in the server logs."
    assert job.current_step == "Pipeline failed"


@pytest.mark.parametrize("fails", [False, True])
def test_pipeline_gives_back_what_it_held(pipeline, monkeypatch, fails):
    """However the run ends, its unspent held requests go back (ADR 0021)."""
    from app.llm import capacity

    if fails:
        def boom(name):
            raise RuntimeError("yfinance exploded")
        monkeypatch.setattr(sources, "scrape_vendor_financials", boom)
    hold = capacity.Hold("eval-job-p", {"openai/gpt-oss-120b": 10})
    asyncio.run(capacity.reserve(hold))
    job = pipeline.run(hold=hold)
    assert job.status == ("failed" if fails else "complete")
    assert asyncio.run(capacity.reserved("openai/gpt-oss-120b")) == 0


def test_pipeline_model_provider_outage_is_explained(pipeline, monkeypatch):
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    def boom(name):
        raise groq.APIConnectionError(request=request)
    monkeypatch.setattr(sources, "scrape_vendor_financials", boom)
    job = pipeline.run()
    assert job.error == "Could not reach the AI model provider. Try again in a few minutes."


def test_pipeline_records_why_an_agent_failed(pipeline):
    pipeline.agents["operational"] = RuntimeError("model returned garbage")
    pipeline.agents["strategic"] = AgentOutputError("could not parse")
    result = pipeline.run().result
    assert result["agent_errors"] == {
        "operational": "Unexpected error (RuntimeError). The details are in the server logs.",
        "strategic": "The AI model's answer was incomplete or unusable.",
    }
    assert set(result["agent_models"]) == {"financial", "compliance", "reputation"}


def test_pipeline_reports_each_agents_model(pipeline):
    for name in pipeline.agents:
        pipeline.agents[name] = {**agent_output(), "model": "openai/gpt-oss-120b"}
    result = pipeline.run().result
    assert result["agent_models"] == {name: "openai/gpt-oss-120b" for name in pipeline.agents}
    assert (result["fallback_agents"], result["agent_errors"]) == ([], {})


def test_pipeline_records_the_prompts_and_models_on_the_evaluation(pipeline):
    """ADR 0029: the row says which prompt versions and models produced it."""
    for name in pipeline.agents:
        pipeline.agents[name] = {**agent_output(), "model": "openai/gpt-oss-120b"}
    pipeline.agents["compliance"] = {**agent_output(), "model": "openai/gpt-oss-20b"}
    job = pipeline.run(job_id="job-prov")
    assert job.result["prompt_hash"] == pipeline_module.PROMPT_HASH
    assert job.result["model_id"] == "openai/gpt-oss-120b,openai/gpt-oss-20b"
    [row] = fetch(pipeline.Session, Evaluation, evaluation_id="eval-job-prov")
    assert (row.prompt_hash, row.model_id) == (
        pipeline_module.PROMPT_HASH, "openai/gpt-oss-120b,openai/gpt-oss-20b"
    )


def test_an_evaluation_with_no_agent_records_no_model(pipeline):
    for name in pipeline.agents:
        pipeline.agents[name] = RuntimeError("down")
    job = pipeline.run(job_id="job-none")
    assert job.result["model_id"] is None
    [row] = fetch(pipeline.Session, Evaluation, evaluation_id="eval-job-none")
    assert row.prompt_hash == pipeline_module.PROMPT_HASH and row.model_id is None


def test_pipeline_falls_back_when_the_daily_limit_is_used_up(pipeline, monkeypatch):
    """ADR 0019: compliance runs on the fallback model; nothing auto-approves."""
    from app.agents import retry
    from app.llm.config import current_model

    async def no_wait(seconds):
        raise AssertionError("a daily limit is not waited out")
    monkeypatch.setattr(retry, "asyncio", SimpleNamespace(sleep=no_wait))

    async def compliance(state):
        if current_model() == "openai/gpt-oss-120b":
            raise RuntimeError("Error code: 429 - Rate limit reached for model "
                               "`openai/gpt-oss-120b` on tokens per day (TPD): Limit 200000")
        return {**agent_output(), "model": current_model()}
    monkeypatch.setattr(pipeline_module, "run_compliance_agent", compliance)

    result = pipeline.run().result
    assert result["fallback_agents"] == ["compliance"]
    assert result["agent_models"]["compliance"] == "openai/gpt-oss-20b"
    assert result["agent_scores"]["compliance"] == 85.0
    assert result["recommendation"] == "REVIEW"    # all 85s would otherwise APPROVE


@pytest.fixture
def log_lines():
    """Capture JSON log lines at DEBUG for the duration of a test."""
    buf = io.StringIO()
    configure_logging("DEBUG", "json", stream=buf)
    yield lambda: [json.loads(x) for x in buf.getvalue().splitlines() if x.strip()]
    configure_logging(settings.log_level, settings.log_format)


def test_pipeline_runs_on_the_chosen_company_and_says_which(pipeline):
    job = pipeline.run(job_id="job-ibm", company=vendors.IBM)
    assert job.status == "complete", job.error
    assert pipeline.discovered_for == vendors.IBM  # certifications read for IBM itself
    assert job.result["vendor_identity"]["company_id"] == "wd:Q37156"
    [row] = fetch(pipeline.Session, Evaluation, evaluation_id="eval-job-ibm")
    assert row.vendor_identity == vendors.IBM.as_dict()
    # The certification cache is the company's, whatever name it was typed as
    assert fetch(pipeline.Session, CertCache, vendor_name=cert_cache_key("wd:q37156"))


def test_pipeline_binds_job_id_and_vendor_to_every_log_line(pipeline, log_lines):
    pipeline.run(job_id="job-log", vendor="Okta")
    lines = [x for x in log_lines() if x["logger"].startswith("app.")]
    events = [x["event"] for x in lines]
    assert events[0] == "job.started" and "job.completed" in events
    assert {(x.get("job_id"), x.get("vendor"), x.get("org_id")) for x in lines} == {("job-log", "Okta", ORG)}

    [done] = [x for x in lines if x["event"] == "job.completed"]
    assert (done["recommendation"], done["level"]) == ("APPROVE", "info")


def test_pipeline_job_context_is_unbound_afterwards(pipeline, log_lines):
    pipeline.run(job_id="job-after")
    get_logger("app.test").info("after")
    [after] = [x for x in log_lines() if x["event"] == "after"]
    assert not {"job_id", "vendor", "org_id"} & set(after)


def test_pipeline_failure_is_logged_with_traceback(pipeline, monkeypatch, log_lines):
    def boom(name):
        raise RuntimeError("yfinance exploded")
    monkeypatch.setattr(sources, "scrape_vendor_financials", boom)
    pipeline.run(job_id="job-err")
    [failed] = [x for x in log_lines() if x["event"] == "job.failed"]
    assert failed["level"] == "error" and failed["job_id"] == "job-err"
    assert failed["error"] == "RuntimeError: yfinance exploded"
    assert "Traceback" in failed["exception"]


def test_pipeline_injects_rag_context_per_agent(pipeline):
    pipeline.rag_context = "KNOWLEDGE BASE CONTEXT"
    pipeline.run()
    assert pipeline.agent_states["financial"]["financial_data"]["rag_context"] == "KNOWLEDGE BASE CONTEXT"
    assert pipeline.agent_states["strategic"]["strategic_data"]["rag_context"] == "KNOWLEDGE BASE CONTEXT"


def test_pipeline_cert_cache_hit_skips_discovery(pipeline):
    add_rows(pipeline.Session, CertCache(vendor_name=cert_cache_key("unlisted:okta"), cached_at=ts(60), **DISCOVERED))
    pipeline.run()
    assert pipeline.discover_calls == 0


def test_pipeline_caches_meaningful_discovery(pipeline):
    pipeline.run()
    assert pipeline.discover_calls == 1
    assert fetch(pipeline.Session, CertCache, vendor_name=cert_cache_key("unlisted:okta"))


def test_pipeline_does_not_cache_csa_star_only_results(pipeline):
    pipeline.discovered = {**DISCOVERED, "certifications_found": ["CSA_STAR"],
                           "certification_evidence_tiers": {"CSA_STAR": "CORROBORATED"}}
    pipeline.run()
    assert fetch(pipeline.Session, CertCache, vendor_name=cert_cache_key("unlisted:okta")) == []


def test_pipeline_merges_cert_tiers_into_compliance_output(pipeline):
    job = pipeline.run()
    [row] = fetch(pipeline.Session, Evaluation, evaluation_id="eval-job-p")
    assert row.agent_outputs["compliance"]["certification_evidence_tiers"] == \
        DISCOVERED["certification_evidence_tiers"]


def test_pipeline_applies_custom_weights(pipeline):
    pipeline.agents["financial"] = agent_output(score=0.0)
    weights = {"financial": 1.0, "compliance": 0.0, "operational": 0.0,
               "reputation": 0.0, "strategic": 0.0}
    assert pipeline.run(weights=weights).result["composite_score"] == 0.0


# ── CORS ──────────────────────────────────────────────────

@pytest.mark.parametrize("raw, expected", [
    (None, ["http://localhost:5173"]),
    ("", ["http://localhost:5173"]),
    ("   ", ["http://localhost:5173"]),
    ("https://vendoriq.example.com", ["https://vendoriq.example.com"]),
    (" http://localhost:5173/ , https://app.example.com ,", ["http://localhost:5173", "https://app.example.com"]),
])
def test_cors_origins_parsing(raw, expected):
    assert main_api._cors_origins(raw) == expected


def preflight(origin):
    return call("OPTIONS", "/api/v1/evaluations", headers={
        "Origin": origin, "Access-Control-Request-Method": "GET"})


def test_cors_allows_default_frontend_origin():
    resp = preflight("http://localhost:5173")
    assert resp.status_code == 200
    assert resp.headers["access-control-allow-origin"] == "http://localhost:5173"


def test_cors_lets_the_frontend_read_www_authenticate():
    # The frontend tells a step-up 401 from an expired token by this header
    resp = call("GET", "/health", signed_in=False, headers={"Origin": "http://localhost:5173"})
    exposed = resp.headers["access-control-expose-headers"].lower()
    assert "www-authenticate" in exposed


def test_cors_rejects_other_origins():
    resp = preflight("https://evil.example.com")
    assert "access-control-allow-origin" not in resp.headers


# ── truncated_agents in the job result ────────────────────

def test_pipeline_result_lists_truncated_agents(pipeline):
    pipeline.agents["financial"] = agent_output(truncated=True,
        red_flags=["Agent output was truncated — red flags may be incomplete"])
    job = pipeline.run()
    assert job.result["truncated_agents"] == ["financial"]
    assert job.result["recommendation"] == "REVIEW"


def test_pipeline_result_has_empty_truncated_agents_when_none(pipeline):
    assert pipeline.run().result["truncated_agents"] == []
