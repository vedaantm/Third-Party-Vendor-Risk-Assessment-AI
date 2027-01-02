"""
The cross-tenant matrix (Phase 1 item 13), on SQLite and on Postgres
(make test-postgres, and CI: as the app's role, under row-level security).

Two orgs. Org B owns one of everything: a job, an evaluation, an
engagement, an API key, audit events. Then org A's caller, holding every
org role and a fresh sign-in, so permissions are never the reason for a
refusal:

- calls every route that takes an id with org B's id, and gets 404;
- calls every list route, and sees nothing of org B's;
- does the same with an API key of org A's.

The route list comes from the app itself (test_auth.walk), so a new route
is in the matrix the day it's added. One that takes an id this file can't
fill in fails the test until it's added to RESOURCES below.

The other two isolation checks of item 13 live with what they check:
- every route needs a token (test_auth.py: by dependency and by calling
  each without one);
- a query with no org set returns zero rows from every tenant table
  (test_rls.py::test_with_no_org_every_tenant_table_looks_empty).
"""

import re
import time
from datetime import UTC, datetime, timedelta

import pytest
from auth_tokens import ORG, OTHER_ORG, bearer
from test_auth import walk
from test_decisions import run

import main_api
from app.db import tenant
from app.db.models import ApiKey, Evaluation, Job, VendorEngagement
from app.db.repositories import AuditRepository
from app.services import api_keys

A_USER = "a0000000-0000-4000-8000-00000000a001"
B_USER = "b0000000-0000-4000-8000-00000000b001"
EVERY_ROLE = ["org_admin", "risk_manager", "analyst", "approver", "viewer", "auditor"]

# Org B's resources, one per kind of id a route takes
RESOURCES = {
    "job_id": "job-of-org-b",
    "evaluation_id": "eval-of-org-b",
    "engagement_id": "e0000000-0000-4000-8000-00000000e00b",
    "key_id": "c0000000-0000-4000-8000-00000000c00b",
    "contact_id": "c0000000-0000-4000-8000-00000000c10b",
    "document_id": "d0000000-0000-4000-8000-00000000d00b",
    "question_id": "IAM-01",
    # Public reference data (ADR 0023): no org owns a company, so an unknown
    # id is a 404 for everyone; test_companies checks both orgs see the same
    "company_id": "wd:Q0",
}
B_MARK = "GlobexOnlyVendor"  # in org B's rows; never in org A's answers

# Bodies that pass validation, so the 404 comes from the lookup, not a 422
BODIES = {
    ("POST", "/api/v1/evaluations/{evaluation_id}/decisions"): {"decision": "reject"},
    ("POST", "/api/v1/engagements/{engagement_id}/invite"): {},
    ("POST", "/api/v1/engagements/{engagement_id}/contacts"): {"email": "a@b.example"},
    (
        "POST",
        "/api/v1/engagements/{engagement_id}/documents/{document_id}/registry-check",
    ): {"registry": "iaf", "outcome": "confirmed"},
    (
        "PATCH",
        "/api/v1/engagements/{engagement_id}/questionnaire/answers/{question_id}",
    ): {"action": "accept"},
}

# Lists of shared public data, not of anyone's org
SHARED_LISTS = {("GET", "/api/v1/companies/search")}


def org_b_key() -> str:
    return api_keys.new_key()


@pytest.fixture
def seeded(db):
    key = org_b_key()

    async def go():
        async with db.inspect() as s:
            s.add_all(
                [
                    Job(
                        org_id=OTHER_ORG,
                        job_id=RESOURCES["job_id"],
                        vendor_name=B_MARK,
                        run_by=B_USER,
                    ),
                    Evaluation(
                        org_id=OTHER_ORG,
                        evaluation_id=RESOURCES["evaluation_id"],
                        vendor_name=B_MARK,
                        company_name=B_MARK,
                        recommendation="REJECT",
                        run_by=B_USER,
                    ),
                    VendorEngagement(
                        id=RESOURCES["engagement_id"],
                        org_id=OTHER_ORG,
                        vendor_name=B_MARK,
                        company_name=B_MARK,
                        invite_token_hash="b" * 64,
                        invite_expires_at=datetime.now(UTC) + timedelta(days=7),
                    ),
                    ApiKey(
                        id=RESOURCES["key_id"],
                        org_id=OTHER_ORG,
                        name=B_MARK,
                        prefix=api_keys.prefix_of(key),
                        key_hash=api_keys.key_hash(key),
                        permissions=["can_view", "can_run"],
                        created_by=B_USER,
                    ),
                ]
            )
            await s.commit()
        with tenant.tenant_scope(OTHER_ORG):
            async with db.app() as s:
                await AuditRepository(s).record(
                    actor=B_USER,
                    action="api_key.created",
                    target_type="api_key",
                    target_id=RESOURCES["key_id"],
                    details={"name": B_MARK},
                )
                await s.commit()

    run(go())
    return key


def org_a_person():
    return bearer(sub=A_USER, org_id=ORG, roles=EVERY_ROLE, auth_time=int(time.time()))


def guarded_routes():
    return sorted(
        (path, method) for path, method, guarded in walk(main_api.app.routes) if guarded
    )


def with_ids(path: str) -> str:
    def fill(match):
        name = match.group(1)
        assert name in RESOURCES, (
            f"{path} takes {{{name}}}: add an org B resource for it to RESOURCES"
        )
        return RESOURCES[name]

    return re.sub(r"\{(\w+)\}", fill, path)


def call(client, method, path, headers):
    body = BODIES.get((method, path))
    return client.request(
        method,
        with_ids(path),
        headers=headers,
        **({"json": body} if body is not None else {}),
    )


def test_the_matrix_covers_the_api():
    routes = guarded_routes()
    with_id = [r for r in routes if "{" in r[0]]
    assert len(with_id) >= 8 and len(routes) - len(with_id) >= 6


def test_every_route_with_an_id_is_a_404_on_another_orgs_resource(db, client, seeded):
    for path, method in guarded_routes():
        if "{" not in path:
            continue
        response = call(client, method, path, org_a_person())
        assert response.status_code == 404, (
            method,
            path,
            response.status_code,
            response.text,
        )
        assert B_MARK not in response.text


def test_no_list_shows_another_orgs_rows(db, client, seeded):
    checked = 0
    for path, method in guarded_routes():
        if "{" in path or method != "GET" or (method, path) in SHARED_LISTS:
            continue
        response = call(client, method, path, org_a_person())
        assert response.status_code == 200, (method, path, response.status_code)
        for value in (B_MARK, B_USER, *RESOURCES.values()):
            assert value not in response.text, (path, value)
        checked += 1
    assert checked >= 5


def test_an_api_key_is_held_to_its_org_the_same_way(db, client, seeded):
    """Org A's key, given everything a key can be given."""

    async def make_key():
        key = api_keys.new_key()
        async with db.inspect() as s:
            s.add(
                ApiKey(
                    org_id=ORG,
                    name="a",
                    prefix=api_keys.prefix_of(key),
                    key_hash=api_keys.key_hash(key),
                    permissions=["can_view", "can_run"],
                    created_by=A_USER,
                )
            )
            await s.commit()
        return key

    headers = {"Authorization": f"Bearer {run(make_key())}"}
    for path, method in guarded_routes():
        response = call(client, method, path, headers)
        if "{" in path:
            # 404 where the key may act, 403 where it may not: never org B's data
            assert response.status_code in (403, 404), (
                method,
                path,
                response.status_code,
            )
        assert B_MARK not in response.text, (method, path)


def test_org_bs_own_key_still_reaches_its_resources(db, client, seeded):
    """The matrix's 404s come from the org, not from broken routes."""
    headers = {"Authorization": f"Bearer {seeded}"}
    for path in (
        "/api/v1/jobs/{job_id}",
        "/api/v1/evaluations/{evaluation_id}",
        "/api/v1/engagements/{engagement_id}",
    ):
        assert call(client, "GET", path, headers).status_code == 200, path
