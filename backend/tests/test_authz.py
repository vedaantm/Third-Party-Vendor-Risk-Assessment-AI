"""
Permissions (Phase 1 item 8, ADR 0013).

- Every route but /health and the vendor portal declares exactly the
  permission the agreed matrix gives it; a new route without one fails.
- The role matrix: which token roles get which permission. Offline from
  model.json (tests/authz_fake.py), and against a real OpenFGA when
  TEST_OPENFGA_URL is set (make test-openfga, and CI).
- Over HTTP: a missing permission is a 403 before the route runs; OpenFGA
  down is a 503, never a pass.
- The OpenFGA client: store and model set up once and reused, a changed
  model written, a vanished store recreated, a wrong key or no server
  failing closed. Token roles only become tuples in the token's org, and
  vendor_contact never does.

The model's own tests (business units, assessments, vendor contacts) are in
app/authz/model.fga.yaml: `make fga-test`.
"""

import asyncio
import copy
import os
import uuid

import httpx
import pytest
from auth_tokens import ORG, OTHER_ORG, bearer
from authz_fake import LocalAuthorizer
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

import main_api
from app import authz
from app.auth import Principal
from app.authz import (
    AuthorizationUnavailable,
    OpenFGAAuthorizer,
    contextual_tuples,
    org_object,
)

TEST_OPENFGA_URL = os.environ.get("TEST_OPENFGA_URL")
TEST_OPENFGA_TOKEN = os.environ.get("TEST_OPENFGA_TOKEN")


def run(coro):
    return asyncio.run(coro)


# ── Every route's permission ──────────────────────────────

VIEW, RUN = "can_view", "can_run"

ROUTE_PERMISSIONS = {
    ("GET", "/"): VIEW,
    ("POST", "/api/v1/evaluate"): RUN,
    ("GET", "/api/v1/jobs/{job_id}"): VIEW,
    ("GET", "/api/v1/jobs/{job_id}/events"): VIEW,
    ("GET", "/api/v1/jobs"): VIEW,
    ("GET", "/api/v1/companies/search"): VIEW,
    ("GET", "/api/v1/companies/{company_id}"): VIEW,
    ("GET", "/api/v1/evaluations"): VIEW,
    ("GET", "/api/v1/evaluations/{evaluation_id}"): VIEW,
    ("GET", "/api/v1/evaluations/{evaluation_id}/report"): VIEW,
    ("GET", "/api/v1/rag/stats"): VIEW,
    ("GET", "/api/v1/evaluations/{evaluation_id}/decisions"): VIEW,
    ("POST", "/api/v1/evaluations/{evaluation_id}/decisions"): "can_approve",
    ("GET", "/api/v1/api-keys"): "can_manage_api_keys",
    ("POST", "/api/v1/api-keys"): "can_manage_api_keys",
    ("DELETE", "/api/v1/api-keys/{key_id}"): "can_manage_api_keys",
    ("GET", "/api/v1/audit-events"): "can_export_audit",
    ("GET", "/api/v1/audit-events/verify"): "can_export_audit",
    ("POST", "/api/v1/engagements"): RUN,
    ("GET", "/api/v1/engagements"): VIEW,
    ("GET", "/api/v1/engagements/{engagement_id}"): VIEW,
    ("POST", "/api/v1/engagements/{engagement_id}/invite"): RUN,
    ("POST", "/api/v1/engagements/{engagement_id}/contacts"): RUN,
    ("GET", "/api/v1/engagements/{engagement_id}/contacts"): VIEW,
    ("DELETE", "/api/v1/engagements/{engagement_id}/contacts/{contact_id}"): RUN,
    (
        "POST",
        "/api/v1/engagements/{engagement_id}/documents/{document_id}/registry-check",
    ): RUN,
    ("GET", "/api/v1/engagements/{engagement_id}/questionnaire"): VIEW,
    (
        "PATCH",
        "/api/v1/engagements/{engagement_id}/questionnaire/answers/{question_id}",
    ): RUN,
}

# No token and no permission: the health checks, and the vendor portal,
# whose invite token is its own credential (ADR 0005)
OPEN_ROUTES = {
    ("GET", "/health"),
    ("GET", "/healthz"),
    ("GET", "/readyz"),
    ("GET", "/api/v1/health"),
    ("GET", "/api/v1/portal"),
    ("POST", "/api/v1/portal/documents"),
    ("POST", "/api/v1/portal/documents/upload-url"),
    ("POST", "/api/v1/portal/documents/uploads/{upload_id}/complete"),
    ("GET", "/api/v1/portal/questionnaire"),
    ("PUT", "/api/v1/portal/questionnaire/answers"),
}


def _permissions(route: APIRoute, inherited: tuple = ()) -> list[str]:
    """The permissions a route requires: its own dependencies, nested ones,
    and those of the router it was included with."""
    found = [
        d.dependency.permission
        for d in inherited
        if hasattr(d.dependency, "permission")
    ]
    stack = list(route.dependant.dependencies)
    while stack:
        dep = stack.pop()
        permission = getattr(dep.call, "permission", None)
        if permission:
            found.append(permission)
        stack.extend(dep.dependencies)
    return found


def _walk(routes, prefix: str = "", inherited: tuple = ()):
    """(method, full path), route, include-level dependencies. FastAPI wraps
    each included router (_IncludedRouter); descend into it."""
    for route in routes:
        if isinstance(route, APIRoute):
            for method in route.methods - {"HEAD", "OPTIONS"}:
                yield (method, prefix + route.path), route, inherited
        elif hasattr(route, "original_router"):
            context = route.include_context
            yield from _walk(
                route.original_router.routes,
                prefix + (context.prefix or ""),
                inherited + tuple(context.dependencies or ()),
            )


def _api_routes():
    yield from _walk(main_api.app.routes)


def test_every_route_declares_exactly_its_permission():
    seen = {
        key: _permissions(route, inherited) for key, route, inherited in _api_routes()
    }
    gated = {key: perms for key, perms in seen.items() if key not in OPEN_ROUTES}
    assert {key: perms for key, perms in gated.items()} == {
        key: [perm] for key, perm in ROUTE_PERMISSIONS.items()
    }
    assert all(seen[key] == [] for key in OPEN_ROUTES)


def test_the_route_check_catches_a_route_without_a_permission():
    from fastapi import FastAPI

    app = FastAPI()

    @app.get("/x")
    async def unguarded():
        return {}

    [(_, route)] = [
        ((m, r.path), r)
        for r in app.routes
        if isinstance(r, APIRoute)
        for m in r.methods
    ]
    assert _permissions(route) == []


# ── The role matrix ───────────────────────────────────────

ROLES = [
    "org_admin",
    "risk_manager",
    "analyst",
    "approver",
    "viewer",
    "auditor",
    "vendor_contact",
]

# (permission) -> roles that have it in their own org
MATRIX = {
    "can_view": {
        "org_admin",
        "risk_manager",
        "analyst",
        "approver",
        "viewer",
        "auditor",
    },
    "can_run": {"org_admin", "analyst"},
    "can_approve": {"org_admin", "approver"},
    "can_manage_policy": {"org_admin", "risk_manager"},
    "can_manage_members": {"org_admin"},
    "can_manage_api_keys": {"org_admin"},
    "can_export_audit": {"org_admin", "auditor"},
}


def principal(*roles: str, org: str = ORG) -> Principal:
    return Principal(user_id=str(uuid.uuid4()), org_id=org, roles=frozenset(roles))


@pytest.fixture
def openfga():
    """
    Run `use(fga)` against a real OpenFGA, with a store of its own that is
    deleted afterwards. All in one event loop: the client's connections
    belong to the loop that opened them, as in the app.
    """
    if not TEST_OPENFGA_URL:
        pytest.skip("set TEST_OPENFGA_URL (make test-openfga) to run against OpenFGA")

    def with_openfga(use):
        async def go():
            fga = OpenFGAAuthorizer(
                TEST_OPENFGA_URL,
                f"vendoriq-test-{uuid.uuid4().hex[:8]}",
                api_token=TEST_OPENFGA_TOKEN,
            )
            try:
                return await use(fga)
            finally:
                if fga._ready is not None:
                    await fga._client.delete(f"/stores/{fga._ready.store_id}")
                await fga.aclose()

        return run(go())

    return with_openfga


@pytest.fixture(params=["model.json", "openfga"])
def with_checker(request):
    """Run `use(checker)` with the offline stand-in, or a real OpenFGA."""
    if request.param == "openfga":
        return request.getfixturevalue("openfga")
    return lambda use: run(use(LocalAuthorizer()))


def test_the_role_matrix(with_checker):
    async def use(checker):
        got = {}
        for permission in MATRIX:
            got[permission] = {
                role
                for role in ROLES
                if await checker.check(principal(role), permission, org_object(ORG))
            }
        return got

    assert with_checker(use) == MATRIX


def key(*grants: str, org: str = ORG, roles: tuple[str, ...] = ()) -> Principal:
    key_id = str(uuid.uuid4())
    return Principal(
        user_id=f"api_key:{key_id}",
        org_id=org,
        roles=frozenset(roles),
        api_key_id=key_id,
        key_grants=frozenset(grants),
    )


@pytest.mark.parametrize(
    "grants, allowed",
    [
        (("can_view",), {"can_view"}),
        (("can_run",), {"can_run"}),
        (("can_view", "can_run"), {"can_view", "can_run"}),
        ((), set()),
        # Not something a key can be given: ignored, never passed through
        (("can_approve", "can_manage_api_keys", "org_admin"), set()),
    ],
)
def test_an_api_key_gets_exactly_its_grants(with_checker, grants, allowed):
    """On the real server too: view_key and run_key accept api_key subjects only."""

    async def use(checker):
        return {
            permission
            for permission in MATRIX
            if await checker.check(key(*grants), permission, org_object(ORG))
        }

    assert with_checker(use) == allowed


def test_an_api_key_holds_only_in_its_org_and_ignores_roles(with_checker):
    async def use(checker):
        return (
            await checker.check(
                key("can_view", org=OTHER_ORG), "can_view", org_object(ORG)
            ),
            # A key never carries a person's roles, even if one were set
            await checker.check(
                key(roles=("org_admin",)), "can_approve", org_object(ORG)
            ),
        )

    assert with_checker(use) == (False, False)


def test_a_keys_tuples_name_the_key_not_a_user():
    k = key("can_view", "can_run", "can_approve")
    assert contextual_tuples(k) == [
        {"user": f"api_key:{k.api_key_id}", "relation": r, "object": org_object(ORG)}
        for r in ("run_key", "view_key")
    ]


def test_no_role_or_only_keycloak_defaults_means_no_permission(with_checker):
    nobody = principal()
    defaults = principal("default-roles-vendoriq", "offline_access")

    async def use(checker):
        return [
            await checker.check(p, permission, org_object(ORG))
            for p in (nobody, defaults)
            for permission in MATRIX
        ]

    assert not any(with_checker(use))


def test_roles_hold_only_in_the_tokens_org(with_checker):
    admin = principal("org_admin", org=ORG)

    async def use(checker):
        return [
            await checker.check(admin, permission, org_object(OTHER_ORG))
            for permission in MATRIX
        ]

    assert not any(with_checker(use))


def test_tuples_are_only_the_org_roles_in_the_tokens_org():
    p = principal("analyst", "vendor_contact", "default-roles-vendoriq")
    assert contextual_tuples(p) == [
        {
            "user": f"user:{p.user_id}",
            "relation": "analyst",
            "object": f"organization:{ORG}",
        }
    ]


# ── Over HTTP ─────────────────────────────────────────────


@pytest.fixture
def client(monkeypatch):
    async def role_is_fine(engine):
        return None

    # No database here; tests/test_rls.py covers the role check
    monkeypatch.setattr(main_api, "check_app_role", role_is_fine)
    with TestClient(main_api.app) as c:
        yield c


@pytest.mark.parametrize(
    "roles, path, status",
    [
        (["viewer"], "/", 200),
        (["auditor"], "/", 200),
        (["vendor_contact"], "/", 403),
        ([], "/", 403),
    ],
)
def test_a_view_route_needs_can_view(client, roles, path, status):
    response = client.get(path, headers=bearer(roles=roles))
    assert response.status_code == status
    if status == 403:
        assert response.json() == {"detail": authz.FORBIDDEN}


@pytest.mark.parametrize(
    "roles", [["viewer"], ["approver"], ["auditor"], ["risk_manager"]]
)
def test_only_analysts_and_admins_can_run(client, roles, monkeypatch):
    from app.api import routes

    ran = []

    async def record(**kwargs):
        ran.append(kwargs)

    monkeypatch.setattr(routes, "_run_evaluation_pipeline", record)
    response = client.post(
        "/api/v1/evaluate", json={"vendor_name": "Okta"}, headers=bearer(roles=roles)
    )
    assert response.status_code == 403
    assert ran == []  # refused before the route ran


def test_the_check_is_for_the_caller_on_their_own_org(client, authorizer):
    client.get("/", headers=bearer(roles=["viewer"], sub="user-42"))
    assert authorizer.calls == [("user-42", "can_view", f"organization:{ORG}")]


def test_permissions_unknown_is_a_503_never_a_pass(client, authorizer):
    authorizer.unavailable = True
    response = client.get("/", headers=bearer(roles=["org_admin"]))
    assert response.status_code == 503
    assert response.json() == {"detail": authz.UNAVAILABLE}


def test_no_token_is_still_a_401_before_any_permission_check(client, authorizer):
    assert client.get("/").status_code == 401
    assert authorizer.calls == []


# ── The OpenFGA client, offline ───────────────────────────


def _fake_openfga(handler):
    return OpenFGAAuthorizer(
        "http://openfga.test", "vendoriq", transport=httpx.MockTransport(handler)
    )


def test_a_server_error_fails_closed():
    fga = _fake_openfga(lambda request: httpx.Response(500, text="boom"))
    with pytest.raises(AuthorizationUnavailable, match="500"):
        run(fga.check(principal("analyst"), "can_view", org_object(ORG)))


def test_no_server_fails_closed():
    def refuse(request):
        raise httpx.ConnectError("refused")

    with pytest.raises(AuthorizationUnavailable, match="unreachable"):
        run(
            _fake_openfga(refuse).check(
                principal("analyst"), "can_view", org_object(ORG)
            )
        )


def test_a_forgotten_model_is_set_up_again_once_then_fails_closed():
    """Offline: the retry happens once, and a second "gone" is a 503, not a loop."""
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path))
        if request.url.path == "/stores" and request.method == "GET":
            return httpx.Response(
                200, json={"stores": [{"id": "S", "name": "vendoriq"}]}
            )
        if (
            request.url.path.endswith("/authorization-models")
            and request.method == "GET"
        ):
            return httpx.Response(200, json={"authorization_models": []})
        if request.url.path.endswith("/authorization-models"):
            return httpx.Response(201, json={"authorization_model_id": "M"})
        return httpx.Response(400, json={"code": "authorization_model_not_found"})

    with pytest.raises(AuthorizationUnavailable, match="not found"):
        run(
            _fake_openfga(handler).check(
                principal("analyst"), "can_view", org_object(ORG)
            )
        )
    assert calls.count(("POST", "/stores/S/check")) == 2


# ── The OpenFGA client, against a real server ─────────────


async def _models(fga) -> int:
    assert fga._ready is not None
    body = await fga._request(
        "GET", f"/stores/{fga._ready.store_id}/authorization-models"
    )
    return len(body["authorization_models"])


def test_setup_is_reused_when_nothing_changed(openfga):
    async def use(fga):
        await fga.ensure_ready()
        first = fga._ready
        await fga.ensure_ready()
        return first, fga._ready, await _models(fga)

    first, second, models = openfga(use)
    assert first == second
    assert models == 1


def test_a_changed_model_is_written(openfga):
    async def use(fga):
        await fga.ensure_ready()
        before = fga._ready
        changed = copy.deepcopy(fga.model)
        org = next(
            t for t in changed["type_definitions"] if t["type"] == "organization"
        )
        # viewers may no longer view
        org["relations"]["can_view"]["union"]["child"] = [
            c
            for c in org["relations"]["can_view"]["union"]["child"]
            if c["computedUserset"]["relation"] != "viewer"
        ]
        fga.model = changed
        await fga.ensure_ready()
        allowed = await fga.check(principal("viewer"), "can_view", org_object(ORG))
        return before, fga._ready, allowed

    before, after, allowed = openfga(use)
    assert before.store_id == after.store_id
    assert before.model_id != after.model_id
    assert allowed is False


def test_a_forgotten_store_is_set_up_again_on_the_next_check(openfga):
    """
    An in-memory OpenFGA that restarted no longer knows the store or model
    the client holds; it answers 400 authorization_model_not_found.
    """
    from app.authz import _Ready

    unknown = "01M9XT1VEZC971M131CPGHR3ZZ"

    async def use(fga):
        await fga.ensure_ready()
        real = fga._ready
        fga._ready = _Ready(store_id=unknown, model_id=unknown)
        allowed = await fga.check(principal("analyst"), "can_run", org_object(ORG))
        return real, fga._ready, allowed

    real, now, allowed = openfga(use)
    assert allowed is True
    assert now == real  # found again by name, model unchanged


def test_a_wrong_key_fails_closed():
    if not TEST_OPENFGA_URL or not TEST_OPENFGA_TOKEN:
        pytest.skip("needs TEST_OPENFGA_URL and TEST_OPENFGA_TOKEN (make test-openfga)")

    async def go():
        fga = OpenFGAAuthorizer(
            TEST_OPENFGA_URL, "vendoriq-test-nokey", api_token="wrong"
        )
        try:
            await fga.check(principal("org_admin"), "can_view", org_object(ORG))
        finally:
            await fga.aclose()

    with pytest.raises(AuthorizationUnavailable, match="401"):
        run(go())


def test_the_model_comparison_ignores_server_defaults_but_keeps_direct_relations():
    from app.authz import _comparable, _strip_defaults

    ours = {"schema_version": "1.1", "type_definitions": [{"type": "user"}]}
    server = {
        "id": "01M9",
        "schema_version": "1.1",
        "conditions": {},
        "type_definitions": [{"type": "user", "relations": {}, "metadata": None}],
    }
    assert _comparable(ours) == _comparable(server)
    # `define viewer: [user]` is {"this": {}}: empty, but it is the relation
    assert _strip_defaults({"viewer": {"this": {}}, "module": ""}) == {
        "viewer": {"this": {}}
    }
