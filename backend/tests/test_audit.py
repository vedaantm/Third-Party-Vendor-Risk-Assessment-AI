"""
Tamper-evident audit log (Phase 1 item 11, ADR 0016).

- The chain on its own (app/services/audit.py): any edit, removal or
  reordering is found, and where.
- The API, on SQLite and on Postgres (make test-postgres: as the app's
  role, under row-level security):
  - each recorded action writes one event, in its org's chain;
  - auditors and org admins read and verify their own org's log only;
  - an edit made straight in the database shows up in verify;
  - on Postgres, two events at the same instant don't fork the chain.
- The nightly check (scripts/verify_audit_chain.py) over every org.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from types import SimpleNamespace

import pytest
from auth_tokens import ORG, OTHER_ORG
from sqlalchemy import select, update
from test_api import EVALUATE_BODY
from test_decisions import add_evaluation, as_, run

from app.api import routes
from app.db import tenant
from app.db.models import AuditEvent
from app.db.repositories import AuditRepository
from app.services import audit
from scripts import verify_audit_chain

ADMIN = "a0000000-0000-4000-8000-0000000000a1"
AUDITOR = "a0000000-0000-4000-8000-0000000000a2"
APPROVER = "a0000000-0000-4000-8000-0000000000a3"
ANALYST = "a0000000-0000-4000-8000-0000000000a4"

T0 = datetime(2026, 12, 16, 9, 0, 0, 123456, tzinfo=UTC)


# ── The chain ─────────────────────────────────────────────


def chain(n=4):
    events, prev = [], audit.GENESIS
    for seq in range(1, n + 1):
        e = SimpleNamespace(
            org_id=ORG,
            seq=seq,
            actor=f"user-{seq}",
            action="decision.recorded",
            target_type="evaluation",
            target_id=f"eval-{seq}",
            details={"decision": "approve", "n": seq},
            created_at=T0 + timedelta(seconds=seq),
            prev_hash=prev,
        )
        e.hash = audit.hash_of(e)
        prev = e.hash
        events.append(e)
    return events


def test_an_untouched_chain_is_intact():
    assert audit.verify(chain()) == audit.Verdict(True, 4)
    assert audit.verify([]) == audit.Verdict(True, 0)


def test_the_first_event_links_to_the_genesis_hash():
    first = chain(1)[0]
    assert first.prev_hash == "0" * 64
    expected = audit.chain_hash(
        "0" * 64,
        audit.payload(
            **{
                k: getattr(first, k)
                for k in (
                    "org_id",
                    "seq",
                    "actor",
                    "action",
                    "target_type",
                    "target_id",
                    "details",
                    "created_at",
                )
            }
        ),
    )
    assert first.hash == expected


def test_the_payload_is_one_fixed_form():
    a = audit.payload(
        org_id=ORG,
        seq=1,
        actor="u",
        action="a",
        target_type=None,
        target_id=None,
        details={"b": 1, "a": [2]},
        created_at=T0,
    )
    b = audit.payload(
        org_id=ORG,
        seq=1,
        actor="u",
        action="a",
        target_type=None,
        target_id=None,
        details={"a": [2], "b": 1},
        created_at=T0.astimezone(UTC).replace(tzinfo=None),
    )  # SQLite: naive UTC
    assert a == b
    assert '"created_at":"2026-12-16T09:00:00.123456Z"' in a


@pytest.mark.parametrize(
    "field, value",
    [
        ("actor", "someone-else"),
        ("action", "api_key.created"),
        ("target_id", "eval-999"),
        ("details", {"decision": "reject", "n": 2}),
        ("created_at", T0 + timedelta(days=1)),
        ("org_id", OTHER_ORG),
    ],
)
def test_editing_any_field_breaks_the_chain_at_that_event(field, value):
    events = chain()
    setattr(events[1], field, value)
    verdict = audit.verify(events)
    assert (verdict.intact, verdict.broken_at, verdict.problem) == (
        False,
        2,
        "hash doesn't match",
    )


def test_editing_an_event_and_its_hash_breaks_the_next_link():
    events = chain()
    events[1].actor = "someone-else"
    events[1].hash = audit.hash_of(
        events[1]
    )  # covers its tracks, but not the next event's
    verdict = audit.verify(events)
    assert (verdict.broken_at, verdict.problem) == (3, "prev_hash doesn't match")


def test_removing_an_event_is_found():
    events = chain()
    del events[1]
    assert audit.verify(events).broken_at == 2
    assert audit.verify(events).problem == "an event is missing"


def test_reordering_events_is_found():
    events = chain()
    events[1], events[2] = events[2], events[1]
    assert audit.verify(events).intact is False


def test_removing_the_newest_event_needs_the_api_or_a_count():
    # The chain can't see a truncated tail by itself: the API lists events
    # and the auditor compares counts with an export. Documented in ADR 0016.
    assert audit.verify(chain()[:-1]).intact is True


# ── Through the API ───────────────────────────────────────


def auditor(org=ORG, sub=AUDITOR):
    return as_(sub, "auditor", org=org)


def events(client, headers=None):
    response = client.get("/api/v1/audit-events", headers=headers or auditor())
    assert response.status_code == 200, response.text
    return response.json()["events"]


def verify(client, headers=None):
    return client.get(
        "/api/v1/audit-events/verify", headers=headers or auditor()
    ).json()


@pytest.fixture
def no_pipeline(monkeypatch):
    async def nothing(**kwargs):
        return None

    monkeypatch.setattr(routes, "_run_evaluation_pipeline", nothing)


def test_recorded_actions_build_one_chain(db, client, no_pipeline):
    add_evaluation(db.inspect, run_by=ANALYST)
    admin = as_(ADMIN, "org_admin")
    created = client.post(
        "/api/v1/api-keys",
        json={"name": "ci", "permissions": ["can_view"]},
        headers=admin,
    ).json()
    client.delete(f"/api/v1/api-keys/{created['id']}", headers=admin)
    client.post(
        "/api/v1/evaluations/eval-1/decisions",
        json={"decision": "approve", "reason": "ok"},
        headers=as_(APPROVER),
    )
    client.post("/api/v1/evaluate", json=EVALUATE_BODY, headers=as_(ANALYST, "analyst"))
    eng = client.post(
        "/api/v1/engagements",
        json={"vendor_name": "Okta", "company_name": "Acme"},
        headers=as_(ANALYST, "analyst"),
    ).json()
    client.post(
        f"/api/v1/engagements/{eng['id']}/invite", headers=as_(ANALYST, "analyst")
    )

    listed = events(client)
    assert [(e["seq"], e["action"], e["actor"]) for e in listed] == [
        (6, "engagement.invite_reissued", ANALYST),
        (5, "engagement.created", ANALYST),
        (4, "evaluation.requested", ANALYST),
        (3, "decision.recorded", APPROVER),
        (2, "api_key.revoked", ADMIN),
        (1, "api_key.created", ADMIN),
    ]
    decision = next(e for e in listed if e["action"] == "decision.recorded")
    assert decision["target_id"] == "eval-1"
    assert decision["details"] == {
        "decision": "approve",
        "reason": "ok",
        "ai_recommendation": "APPROVE",
        "outcome": "approved",
    }
    # Never the key itself
    assert created["key"] not in str(listed)
    assert listed[-1]["prev_hash"] == audit.GENESIS
    assert all(newer["prev_hash"] == older["hash"] for newer, older in pairwise(listed))
    assert verify(client) == {
        "intact": True,
        "events": 6,
        "broken_at": None,
        "problem": None,
    }


def test_a_refused_action_records_nothing(db, client):
    add_evaluation(db.inspect, run_by=APPROVER)
    response = client.post(
        "/api/v1/evaluations/eval-1/decisions",
        json={"decision": "approve"},
        headers=as_(APPROVER),
    )
    assert response.status_code == 403  # the runner can't decide
    assert events(client) == []


def test_each_org_has_its_own_chain_and_sees_only_it(db, client):
    for org, sub in ((ORG, ADMIN), (OTHER_ORG, "b0000000-0000-4000-8000-0000000000b1")):
        client.post(
            "/api/v1/api-keys",
            json={"name": "ci", "permissions": ["can_view"]},
            headers=as_(sub, "org_admin", org=org),
        )
    mine, theirs = events(client), events(client, auditor(OTHER_ORG))
    assert [e["seq"] for e in mine] == [1] and [e["seq"] for e in theirs] == [1]
    assert mine[0]["actor"] == ADMIN
    assert mine[0]["hash"] != theirs[0]["hash"]


@pytest.mark.parametrize(
    "roles", [["analyst"], ["approver"], ["viewer"], ["risk_manager"]]
)
def test_only_auditors_and_admins_read_the_log(db, client, roles):
    headers = as_(ANALYST, *roles)
    assert client.get("/api/v1/audit-events", headers=headers).status_code == 403
    assert client.get("/api/v1/audit-events/verify", headers=headers).status_code == 403
    assert (
        client.get("/api/v1/audit-events", headers=as_(ADMIN, "org_admin")).status_code
        == 200
    )


def test_pages_go_back_in_seq(db, client):
    admin = as_(ADMIN, "org_admin")
    for n in range(5):
        client.post(
            "/api/v1/api-keys",
            json={"name": f"k{n}", "permissions": ["can_view"]},
            headers=admin,
        )
    first = client.get("/api/v1/audit-events?limit=2", headers=auditor()).json()
    assert [e["seq"] for e in first["events"]] == [5, 4] and first[
        "next_before_seq"
    ] == 4
    second = client.get(
        "/api/v1/audit-events?limit=10&before_seq=4", headers=auditor()
    ).json()
    assert [e["seq"] for e in second["events"]] == [3, 2, 1] and second[
        "next_before_seq"
    ] is None


def tamper(Session, **values):
    async def go():
        async with Session() as s:
            await s.execute(
                update(AuditEvent).where(AuditEvent.seq == 1).values(**values)
            )
            await s.commit()

    run(go())


def test_an_edit_in_the_database_shows_up_in_verify(db, client):
    admin = as_(ADMIN, "org_admin")
    for n in range(3):
        client.post(
            "/api/v1/api-keys",
            json={"name": f"k{n}", "permissions": ["can_view"]},
            headers=admin,
        )
    assert verify(client)["intact"] is True
    # The database owner rewrites who did it (the app's role can't, test_rls.py)
    tamper(db.inspect, actor="someone-else")
    assert verify(client) == {
        "intact": False,
        "events": 3,
        "broken_at": 1,
        "problem": "hash doesn't match",
    }


def test_unknown_actions_are_refused():
    async def go():
        session = SimpleNamespace()
        with tenant.tenant_scope(ORG):
            await AuditRepository(session).record(actor="u", action="made.up")  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="unknown audit action"):
        run(go())


# ── The nightly check ─────────────────────────────────────


def test_the_nightly_check_covers_every_org(db, client):
    for org, sub in ((ORG, ADMIN), (OTHER_ORG, "b0000000-0000-4000-8000-0000000000b1")):
        client.post(
            "/api/v1/api-keys",
            json={"name": "ci", "permissions": ["can_view"]},
            headers=as_(sub, "org_admin", org=org),
        )
    verdicts = run(verify_audit_chain.check_all(db.app))
    assert sorted(verdicts) == sorted([ORG, OTHER_ORG])
    assert all(v.intact for v in verdicts.values())
    assert verify_audit_chain.report(verdicts) == 0

    tamper(db.inspect, details={"name": "edited"})  # both orgs' first event
    verdicts = run(verify_audit_chain.check_all(db.app))
    assert {org: v.broken_at for org, v in verdicts.items()} == {ORG: 1, OTHER_ORG: 1}
    assert verify_audit_chain.report(verdicts) == 1


# ── Postgres: two at once ─────────────────────────────────


def test_events_at_the_same_instant_take_turns(db):
    if db.kind != "postgres":
        pytest.skip(
            "the advisory lock is Postgres only; SQLite serialises writes anyway"
        )

    async def one(n):
        with tenant.tenant_scope(ORG):
            async with db.app() as s:
                await AuditRepository(s).record(actor=f"u{n}", action="api_key.created")
                await asyncio.sleep(0.05)  # hold the lock a moment
                await s.commit()

    async def all_at_once():
        await asyncio.gather(*(one(n) for n in range(5)))

    run(all_at_once())

    async def stored():
        async with db.inspect() as s:
            return list(
                (await s.execute(select(AuditEvent).order_by(AuditEvent.seq))).scalars()
            )

    rows = run(stored())
    assert [r.seq for r in rows] == [1, 2, 3, 4, 5]
    assert audit.verify(rows).intact
