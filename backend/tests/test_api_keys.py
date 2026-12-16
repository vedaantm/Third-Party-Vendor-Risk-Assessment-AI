"""
API keys for integrations (Phase 1 item 10, ADR 0015).

- The key format and hashing (app/services/api_keys.py).
- The API, on SQLite and on Postgres (make test-postgres: as the app's
  role, under row-level security, the lookup through its SECURITY DEFINER
  function):
  - only org admins manage keys, and creating one needs a recent sign-in;
  - only the key's hash is stored, and the key is shown once;
  - a key gets exactly what it was given, in its own org only, never
    approval or key management;
  - a revoked, unknown or malformed key is a 401;
  - use is recorded (last_used_at), at most once a minute;
  - another org's key is a 404.
"""

import time

import pytest
from auth_tokens import ORG, OTHER_ORG
from sqlalchemy import select, update
from test_api import EVALUATE_BODY
from test_decisions import add_evaluation, as_, run

from app.api import routes
from app.db.models import ApiKey, Job
from app.services import api_keys

ADMIN = "a0000000-0000-4000-8000-0000000000a1"
OTHER_ADMIN = "a0000000-0000-4000-8000-0000000000b1"


# ── The key ───────────────────────────────────────────────


def test_a_new_key_is_well_formed_random_and_labelled():
    a, b = api_keys.new_key(), api_keys.new_key()
    assert a != b
    assert api_keys.well_formed(a) and api_keys.looks_like_api_key(a)
    assert api_keys.prefix_of(a) == a[:12] and a[:12].startswith("viq_")
    assert len(api_keys.key_hash(a)) == 64 and api_keys.key_hash(
        a
    ) != api_keys.key_hash(b)


@pytest.mark.parametrize(
    "key",
    [
        "viq_",
        "viq_zzzzzzzz_" + "a" * 43,
        "viq_0123abcd_" + "a" * 42,
        "viq_0123abcd_" + "!" * 43,
    ],
)
def test_malformed_keys_are_not_well_formed(key):
    assert not api_keys.well_formed(key)


def test_a_keycloak_token_is_not_taken_for_a_key():
    assert not api_keys.looks_like_api_key("eyJhbGciOiJSUzI1NiJ9.e30.sig")


# ── Helpers ───────────────────────────────────────────────


def admin(sub=ADMIN, org=ORG, **claims):
    return as_(sub, "org_admin", org=org, **claims)


def create(client, *permissions, name="CI pipeline", headers=None):
    return client.post(
        "/api/v1/api-keys",
        json={"name": name, "permissions": list(permissions)},
        headers=headers or admin(),
    )


def key_header(key):
    return {"Authorization": f"Bearer {key}"}


def stored_keys(Session):
    async def go():
        async with Session() as s:
            return list((await s.execute(select(ApiKey))).scalars())

    return run(go())


@pytest.fixture
def no_pipeline(monkeypatch):
    calls = []

    async def record(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(routes, "_run_evaluation_pipeline", record)
    return calls


# ── Managing keys ─────────────────────────────────────────


def test_an_admin_creates_a_key_shown_once_and_stored_as_a_hash(db, client):
    response = create(client, "can_view", "can_run", "can_view")
    assert response.status_code == 201, response.text
    body = response.json()
    key = body["key"]
    assert api_keys.well_formed(key)
    assert body["prefix"] == key[:12]
    assert body["permissions"] == ["can_run", "can_view"]  # sorted, deduplicated
    assert body["created_by"] == ADMIN

    [row] = stored_keys(db.inspect)
    assert row.key_hash == api_keys.key_hash(key)
    assert key not in {row.name, row.prefix, row.key_hash}
    assert str(row.org_id) == ORG

    listed = client.get("/api/v1/api-keys", headers=admin()).json()["api_keys"]
    assert [k["id"] for k in listed] == [body["id"]]
    assert "key" not in listed[0] and "key_hash" not in listed[0]


@pytest.mark.parametrize(
    "role", ["analyst", "approver", "auditor", "risk_manager", "viewer"]
)
def test_only_org_admins_manage_keys(db, client, role):
    headers = as_(ADMIN, role)
    assert create(client, "can_view", headers=headers).status_code == 403
    assert client.get("/api/v1/api-keys", headers=headers).status_code == 403
    assert (
        client.delete(f"/api/v1/api-keys/{ADMIN}", headers=headers).status_code == 403
    )
    assert stored_keys(db.inspect) == []


def test_creating_a_key_needs_a_recent_sign_in(db, client):
    response = create(
        client, "can_view", headers=admin(auth_time=int(time.time()) - 600)
    )
    assert response.status_code == 401
    assert "insufficient_user_authentication" in response.headers["www-authenticate"]
    assert stored_keys(db.inspect) == []


@pytest.mark.parametrize(
    "body",
    [
        {"name": "x", "permissions": []},
        {"name": "x", "permissions": ["can_approve"]},
        {"name": "x", "permissions": ["can_manage_api_keys"]},
        {"name": "   ", "permissions": ["can_view"]},
        {"name": "x" * 101, "permissions": ["can_view"]},
    ],
)
def test_a_key_can_only_be_given_view_and_run(db, client, body):
    response = client.post("/api/v1/api-keys", json=body, headers=admin())
    assert response.status_code == 422
    assert stored_keys(db.inspect) == []


# ── Using a key ───────────────────────────────────────────


def test_a_read_only_key_reads_but_cannot_run(db, client, no_pipeline):
    add_evaluation(db.inspect)
    key = create(client, "can_view").json()["key"]
    assert client.get("/api/v1/evaluations", headers=key_header(key)).status_code == 200
    assert (
        client.get("/api/v1/evaluations/eval-1", headers=key_header(key)).status_code
        == 200
    )
    response = client.post(
        "/api/v1/evaluate", json=EVALUATE_BODY, headers=key_header(key)
    )
    assert response.status_code == 403
    assert no_pipeline == []


def test_a_run_key_starts_evaluations_recorded_as_the_key(db, client, no_pipeline):
    created = create(client, "can_run").json()
    response = client.post(
        "/api/v1/evaluate", json=EVALUATE_BODY, headers=key_header(created["key"])
    )
    assert response.status_code == 202, response.text
    assert no_pipeline[0]["run_by"] == f"api_key:{created['id']}"
    assert str(no_pipeline[0]["org_id"]) == ORG

    async def job():
        async with db.inspect() as s:
            return (await s.execute(select(Job.run_by, Job.org_id))).one()

    run_by, org = run(job())
    assert run_by == f"api_key:{created['id']}" and str(org) == ORG


def test_a_key_never_approves_or_manages_keys(db, client):
    add_evaluation(db.inspect)
    key = create(client, "can_view", "can_run").json()["key"]
    response = client.post(
        "/api/v1/evaluations/eval-1/decisions",
        json={"decision": "approve"},
        headers=key_header(key),
    )
    assert response.status_code == 403
    assert client.get("/api/v1/api-keys", headers=key_header(key)).status_code == 403
    assert create(client, "can_view", headers=key_header(key)).status_code == 403
    assert (
        client.get("/api/v1/audit-events", headers=key_header(key)).status_code == 403
    )


def test_a_key_sees_only_its_own_org(db, client):
    add_evaluation(db.inspect, evaluation_id="eval-other", org=OTHER_ORG)
    add_evaluation(db.inspect, evaluation_id="eval-mine")
    key = create(client, "can_view").json()["key"]
    listed = client.get("/api/v1/evaluations", headers=key_header(key)).json()
    ids = [e["evaluation_id"] for e in listed["evaluations"]]
    assert ids == ["eval-mine"]
    assert (
        client.get(
            "/api/v1/evaluations/eval-other", headers=key_header(key)
        ).status_code
        == 404
    )


@pytest.mark.parametrize(
    "raw",
    [
        "viq_0123abcd_" + "a" * 43,  # well formed, but no such key
        "viq_not-a-key",
        "viq_",
    ],
)
def test_unknown_or_malformed_keys_are_401(db, client, raw):
    assert client.get("/api/v1/evaluations", headers=key_header(raw)).status_code == 401


def test_a_revoked_key_stops_working_at_once(db, client):
    created = create(client, "can_view").json()
    key = created["key"]
    assert client.get("/api/v1/evaluations", headers=key_header(key)).status_code == 200

    revoked = client.delete(f"/api/v1/api-keys/{created['id']}", headers=admin())
    assert revoked.status_code == 200
    assert revoked.json()["revoked_at"] is not None
    assert client.get("/api/v1/evaluations", headers=key_header(key)).status_code == 401

    # Twice changes nothing; the row stays, with who revoked it
    again = client.delete(f"/api/v1/api-keys/{created['id']}", headers=admin())
    assert again.json()["revoked_at"] == revoked.json()["revoked_at"]
    [row] = stored_keys(db.inspect)
    assert row.revoked_by == ADMIN


def test_another_orgs_key_is_a_404(db, client):
    theirs = create(
        client, "can_view", headers=admin(OTHER_ADMIN, org=OTHER_ORG)
    ).json()
    assert (
        client.delete(f"/api/v1/api-keys/{theirs['id']}", headers=admin()).status_code
        == 404
    )
    assert (
        client.delete("/api/v1/api-keys/not-a-uuid", headers=admin()).status_code == 404
    )
    assert client.get("/api/v1/api-keys", headers=admin()).json() == {"api_keys": []}
    # and it still works for its own org
    key = key_header(theirs["key"])
    assert client.get("/api/v1/evaluations", headers=key).status_code == 200


def test_use_is_recorded_at_most_once_a_minute(db, client):
    created = create(client, "can_view").json()
    assert created["last_used_at"] is None
    key = key_header(created["key"])

    def last_used():
        [row] = stored_keys(db.inspect)
        return row.last_used_at

    client.get("/api/v1/evaluations", headers=key)
    first = last_used()
    assert first is not None
    client.get("/api/v1/evaluations", headers=key)
    assert last_used() == first  # within the minute: not written again

    async def age_it():
        async with db.inspect() as s:
            await s.execute(
                update(ApiKey).values(last_used_at=first.replace(year=first.year - 1))
            )
            await s.commit()

    run(age_it())
    client.get("/api/v1/evaluations", headers=key)
    assert last_used().year == first.year


def test_a_key_row_holding_more_than_a_key_may_have_gets_only_view_and_run(db):
    """Belt and braces: even a row edited to say can_approve gives no more."""
    from app.auth import _api_key_principal

    key = api_keys.new_key()

    async def go():
        async with db.inspect() as s:
            s.add(
                ApiKey(
                    org_id=ORG,
                    name="x",
                    prefix=api_keys.prefix_of(key),
                    key_hash=api_keys.key_hash(key),
                    permissions=["can_view", "can_approve", "org_admin"],
                    created_by=ADMIN,
                )
            )
            await s.commit()
        async with db.app() as s:
            principal = await _api_key_principal(key, s)
            await s.rollback()
        return principal

    principal = run(go())
    assert principal.key_grants == frozenset({"can_view"})
    assert principal.roles == frozenset()
    assert principal.user_id == f"api_key:{principal.api_key_id}"
