"""
Separation of duties on decisions (Phase 1 item 9, ADR 0014).

- The rules on their own (app/services/decisions.py).
- The API, on SQLite and on Postgres (make test-postgres: migrated, as the
  app's role, under row-level security):
  - the runner can never decide; only approvers can;
  - approving over an AI REJECT needs two different approvers with
    reasons; a reject is final with one;
  - nobody decides twice, and nothing is added once final;
  - a decision needs a sign-in in the last 5 minutes (step-up, RFC 9470);
  - another org's evaluation is a 404;
  - who ran an evaluation is recorded from the token;
  - on Postgres, two approvers at the same instant: exactly one wins.
"""

import asyncio
import time
from types import SimpleNamespace

import httpx
import pytest
from auth_tokens import ORG, OTHER_ORG, bearer
from conftest import make_sessionmaker
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_api import EVALUATE_BODY

import main_api
from app.api import decisions as decisions_api
from app.api import routes
from app.db.database import get_db
from app.db.models import Decision, Evaluation, Job
from app.services import decisions as rules
from app.settings import settings

RUNNER = "aaaaaaaa-0000-4000-8000-000000000001"
APPROVER_A = "bbbbbbbb-0000-4000-8000-000000000002"
APPROVER_B = "cccccccc-0000-4000-8000-000000000003"
APPROVER_C = "dddddddd-0000-4000-8000-000000000004"
ANALYST = "eeeeeeee-0000-4000-8000-000000000005"


def run(coro):
    return asyncio.run(coro)


# ── The rules ─────────────────────────────────────────────


def d(by: str, decision: str):
    return SimpleNamespace(decided_by=by, decision=decision)


@pytest.mark.parametrize(
    "ai, decisions, expected",
    [
        ("APPROVE", [], "pending"),
        ("APPROVE", [d("a", "approve")], "approved"),
        ("REVIEW", [d("a", "approve")], "approved"),
        ("REVIEW", [d("a", "reject")], "rejected"),
        ("APPROVE", [d("a", "reject")], "rejected"),
        ("REJECT", [d("a", "approve")], "awaiting_second_approval"),
        ("REJECT", [d("a", "approve"), d("b", "approve")], "approved"),
        ("REJECT", [d("a", "approve"), d("b", "reject")], "rejected"),
        ("REJECT", [d("a", "reject")], "rejected"),
        # The same approver twice is one approval (the database also refuses it)
        ("REJECT", [d("a", "approve"), d("a", "approve")], "awaiting_second_approval"),
        (None, [d("a", "approve")], "approved"),
    ],
)
def test_outcome(ai, decisions, expected):
    assert rules.outcome(ai, decisions) == expected


@pytest.mark.parametrize(
    "kwargs, expected",
    [
        ({"run_by": None}, (409, rules.NO_RUNNER)),
        ({"user_id": "runner"}, (403, rules.OWN_EVALUATION)),
        ({"decisions": [d("x", "reject")]}, (409, rules.FINAL_ALREADY)),
        (
            {"decisions": [d("me", "approve")], "ai_recommendation": "REJECT"},
            (409, rules.ALREADY_DECIDED),
        ),
        (
            {"ai_recommendation": "REJECT", "decision": "approve"},
            (422, rules.REASON_NEEDED),
        ),
        (
            {"ai_recommendation": "REJECT", "decision": "approve", "reason": "  "},
            (422, rules.REASON_NEEDED),
        ),
        (
            {
                "ai_recommendation": "REJECT",
                "decision": "approve",
                "reason": "Fixed since",
            },
            None,
        ),
        (
            {"ai_recommendation": "REJECT", "decision": "reject"},
            None,
        ),  # agreeing needs no reason
        ({"decision": "approve"}, None),
    ],
)
def test_may_decide(kwargs, expected):
    args = {
        "user_id": "me",
        "run_by": "runner",
        "ai_recommendation": "APPROVE",
        "decisions": [],
        **kwargs,
    }
    refusal = rules.may_decide(**args)
    assert (None if refusal is None else (refusal.status, refusal.detail)) == expected


def test_the_runner_is_refused_before_anything_else():
    refusal = rules.may_decide(
        user_id="runner",
        run_by="runner",
        ai_recommendation="REJECT",
        decisions=[d("x", "reject")],
        decision="approve",
    )
    assert refusal.status == 403


# ── Step-up ───────────────────────────────────────────────


def who(auth_time):
    return SimpleNamespace(auth_time=auth_time)


@pytest.mark.parametrize(
    "age, ok",
    [
        (0, True),
        (299, True),
        (300, True),
        (301, False),
        (3600, False),
        (-10, True),
        (-120, False),
    ],
)
def test_a_decision_needs_a_sign_in_in_the_last_five_minutes(age, ok):
    now = 1_000_000
    assert decisions_api.signed_in_recently(who(now - age), now=now) is ok


def test_no_auth_time_counts_as_too_long_ago():
    assert decisions_api.signed_in_recently(who(None)) is False


def test_the_token_auth_time_reaches_the_principal():
    from auth_tokens import token

    from app.auth import verify_token

    assert verify_token(token(auth_time=12345)).auth_time == 12345
    assert verify_token(token(drop=["auth_time"])).auth_time is None
    assert verify_token(token(auth_time=True)).auth_time is None
    assert verify_token(token(auth_time="12345")).auth_time is None


# ── The API ───────────────────────────────────────────────


@pytest.fixture(params=["sqlite", "postgres"])
def db(request, db_url, monkeypatch):
    """
    (app sessions, inspection sessions). On Postgres the app runs as
    vendoriq_app under row-level security; the test's setup and reads run
    as the owner.
    """
    if request.param == "sqlite":
        app_url = inspect_url = db_url
    else:
        inspect_url, app_url = request.getfixturevalue("rls_urls")
    engine, AppSession = run(make_sessionmaker(app_url))
    inspect_engine, Session = (
        run(make_sessionmaker(inspect_url))
        if inspect_url != app_url
        else (engine, AppSession)
    )

    async def override_get_db():
        async with AppSession() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    main_api.app.dependency_overrides[get_db] = override_get_db
    yield SimpleNamespace(app=AppSession, inspect=Session, kind=request.param)
    main_api.app.dependency_overrides.clear()
    run(engine.dispose())
    if inspect_engine is not engine:
        run(inspect_engine.dispose())


@pytest.fixture
def client(monkeypatch):
    async def role_is_fine(engine):
        return None

    async def nothing_to_recover():
        return []

    # No real database behind the app's own engine here
    monkeypatch.setattr(main_api, "check_app_role", role_is_fine)
    monkeypatch.setattr(
        main_api.document_pipeline, "recover_stuck_documents", nothing_to_recover
    )
    with TestClient(main_api.app) as c:
        yield c


def add_evaluation(
    Session, *, ai="APPROVE", run_by=RUNNER, org=ORG, evaluation_id="eval-1"
):
    async def go():
        async with Session() as s:
            s.add(
                Evaluation(
                    org_id=org,
                    evaluation_id=evaluation_id,
                    vendor_name="Okta",
                    company_name="Acme",
                    recommendation=ai,
                    run_by=run_by,
                )
            )
            await s.commit()

    run(go())
    return evaluation_id


def stored(Session):
    async def go():
        async with Session() as s:
            rows = (
                await s.execute(select(Decision).order_by(Decision.created_at))
            ).scalars()
            return [
                (r.decided_by, r.decision, r.reason, r.ai_recommendation) for r in rows
            ]

    return run(go())


def as_(sub, *roles, org=ORG, **claims):
    """A token for sub; roles default to approver, and claims= may override them."""
    return bearer(
        **{"sub": sub, "roles": list(roles) or ["approver"], "org_id": org, **claims}
    )


def decide(client, sub, decision, reason=None, *, evaluation_id="eval-1", **token):
    body = {"decision": decision, **({"reason": reason} if reason is not None else {})}
    return client.post(
        f"/api/v1/evaluations/{evaluation_id}/decisions",
        json=body,
        headers=as_(sub, **token),
    )


def test_an_approver_approves_what_the_ai_approved(db, client):
    add_evaluation(db.inspect, ai="APPROVE")
    response = decide(client, APPROVER_A, "approve", name="April Approver")
    assert response.status_code == 201
    body = response.json()
    assert body["outcome"] == "approved"
    assert body["required_approvals"] == 1
    assert [x["decided_by_name"] for x in body["decisions"]] == ["April Approver"]
    assert stored(db.inspect) == [(APPROVER_A, "approve", None, "APPROVE")]


def test_the_runner_can_never_decide_even_as_an_approver(db, client):
    add_evaluation(db.inspect, run_by=APPROVER_A)
    response = decide(client, APPROVER_A, "approve")
    assert response.status_code == 403
    assert response.json() == {"detail": rules.OWN_EVALUATION}
    assert stored(db.inspect) == []


@pytest.mark.parametrize(
    "roles", [["analyst"], ["viewer"], ["auditor"], ["risk_manager"]]
)
def test_only_approvers_and_admins_can_decide(db, client, roles):
    add_evaluation(db.inspect)
    response = client.post(
        "/api/v1/evaluations/eval-1/decisions",
        json={"decision": "approve"},
        headers=as_(ANALYST, *roles),
    )
    assert response.status_code == 403
    assert stored(db.inspect) == []


def test_an_org_admin_can_decide(db, client):
    add_evaluation(db.inspect)
    assert decide(client, APPROVER_A, "approve", roles=["org_admin"]).status_code == 201


def test_overriding_a_reject_needs_two_different_approvers_with_reasons(db, client):
    add_evaluation(db.inspect, ai="REJECT")

    no_reason = decide(client, APPROVER_A, "approve")
    assert (
        no_reason.status_code == 422
        and no_reason.json()["detail"] == rules.REASON_NEEDED
    )

    first = decide(client, APPROVER_A, "approve", "Remediated the SOC 2 gap")
    assert first.status_code == 201
    assert first.json()["outcome"] == "awaiting_second_approval"
    assert first.json()["required_approvals"] == 2

    twice = decide(client, APPROVER_A, "approve", "Really sure")
    assert twice.status_code == 409 and twice.json()["detail"] == rules.ALREADY_DECIDED

    second = decide(client, APPROVER_B, "approve", "Agree, verified the report")
    assert second.status_code == 201 and second.json()["outcome"] == "approved"

    after = decide(client, APPROVER_C, "reject")
    assert after.status_code == 409 and after.json()["detail"] == rules.FINAL_ALREADY

    assert [(by, dec) for by, dec, _, _ in stored(db.inspect)] == [
        (APPROVER_A, "approve"),
        (APPROVER_B, "approve"),
    ]


def test_a_second_approver_can_stop_an_override(db, client):
    add_evaluation(db.inspect, ai="REJECT")
    decide(client, APPROVER_A, "approve", "Remediated")
    response = decide(client, APPROVER_B, "reject")
    assert response.status_code == 201 and response.json()["outcome"] == "rejected"


def test_a_reject_is_final_with_one_approver(db, client):
    add_evaluation(db.inspect, ai="APPROVE")
    assert decide(client, APPROVER_A, "reject").json()["outcome"] == "rejected"
    assert decide(client, APPROVER_B, "approve").status_code == 409


def test_an_evaluation_with_no_recorded_runner_cant_be_decided(db, client):
    add_evaluation(db.inspect, run_by=None)
    response = decide(client, APPROVER_A, "approve")
    assert response.status_code == 409 and response.json()["detail"] == rules.NO_RUNNER


def test_another_orgs_evaluation_is_a_404(db, client):
    add_evaluation(db.inspect, org=OTHER_ORG)
    assert decide(client, APPROVER_A, "approve").status_code == 404
    get = client.get("/api/v1/evaluations/eval-1/decisions", headers=as_(APPROVER_A))
    assert get.status_code == 404
    assert stored(db.inspect) == []


@pytest.mark.parametrize(
    "token",
    [{"auth_time": int(time.time()) - 600}, {"drop": ["auth_time"]}],
    ids=["signed-in-10-minutes-ago", "no-auth-time"],
)
def test_an_old_sign_in_must_step_up(db, client, token):
    add_evaluation(db.inspect)
    response = decide(client, APPROVER_A, "approve", **token)
    assert response.status_code == 401
    assert response.json() == {"detail": decisions_api.STEP_UP_NEEDED}
    challenge = response.headers["www-authenticate"]
    assert 'error="insufficient_user_authentication"' in challenge
    assert f'max_age="{settings.step_up_max_age_seconds}"' in challenge
    assert stored(db.inspect) == []


def test_the_step_up_check_comes_after_the_permission_check(db, client):
    """A non-approver with an old sign-in is told 403, not asked to sign in again."""
    add_evaluation(db.inspect)
    response = client.post(
        "/api/v1/evaluations/eval-1/decisions",
        json={"decision": "approve"},
        headers=as_(ANALYST, "analyst", auth_time=int(time.time()) - 600),
    )
    assert response.status_code == 403


# ── What the UI is told ───────────────────────────────────


def you(client, sub, *roles):
    response = client.get(
        "/api/v1/evaluations/eval-1/decisions", headers=as_(sub, *roles)
    )
    assert response.status_code == 200
    return response.json()


def test_the_ui_is_told_who_may_decide(db, client):
    add_evaluation(db.inspect, ai="REJECT")
    assert you(client, APPROVER_A)["you"] == {
        "can_decide": True,
        "why_not": None,
        "reason_required": True,
    }
    assert you(client, RUNNER, "approver")["you"]["why_not"] == rules.OWN_EVALUATION
    assert you(client, ANALYST, "analyst")["you"]["can_decide"] is False
    state = you(client, ANALYST, "viewer")
    assert state["outcome"] == "pending" and state["ai_recommendation"] == "REJECT"

    decide(client, APPROVER_A, "approve", "Remediated")
    assert you(client, APPROVER_A)["you"]["why_not"] == rules.ALREADY_DECIDED
    assert you(client, APPROVER_B)["you"]["can_decide"] is True


# ── Who ran it ────────────────────────────────────────────


def test_the_runner_is_recorded_from_the_token(db, client, monkeypatch):
    calls = []

    async def record(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(routes, "_run_evaluation_pipeline", record)
    response = client.post(
        "/api/v1/evaluate",
        json=EVALUATE_BODY,
        headers=as_(ANALYST, "analyst"),
    )
    assert response.status_code == 202, response.text
    assert calls[0]["run_by"] == ANALYST

    async def job_runner():
        async with db.inspect() as s:
            return (await s.execute(select(Job.run_by))).scalar_one()

    assert run(job_runner()) == ANALYST


# ── Two approvers at the same instant (Postgres row lock) ─


def test_two_approvers_at_once_reach_one_outcome(db, monkeypatch):
    if db.kind != "postgres":
        pytest.skip("SQLite has no row locks; the race needs Postgres")
    add_evaluation(db.inspect, ai="APPROVE")

    async def role_is_fine(engine):
        return None

    monkeypatch.setattr(main_api, "check_app_role", role_is_fine)

    async def both():
        transport = httpx.ASGITransport(app=main_api.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:

            async def one(sub):
                return await c.post(
                    "/api/v1/evaluations/eval-1/decisions",
                    json={"decision": "approve"},
                    headers=as_(sub),
                )

            return await asyncio.gather(one(APPROVER_A), one(APPROVER_B))

    statuses = sorted(r.status_code for r in run(both()))
    assert statuses == [201, 409]
    assert len(stored(db.inspect)) == 1
