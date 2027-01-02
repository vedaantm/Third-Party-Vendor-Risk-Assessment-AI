"""
Sign-in (app/auth.py, ADR 0008): access tokens checked against a JWKS.

Tokens are signed with RSA keys generated in tests/auth_tokens.py and the
JWKS endpoint is stubbed (conftest's `jwks` fixture), so nothing here
touches a network or a Keycloak.
"""

import asyncio
import io
import json
import time

import httpx
import jwt
import pytest
import structlog
from auth_tokens import ORG, USER, bearer, new_key, token
from fastapi.routing import APIRoute
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from sqlalchemy.ext.asyncio import create_async_engine
from starlette.routing import Route

import main_api
from app import auth, telemetry
from app.log import configure_logging
from app.settings import settings

app = main_api.app
PROTECTED = "/"  # needs a principal and nothing else (no database)


def get(path=PROTECTED, headers=None, target=None):
    async def go():
        transport = httpx.ASGITransport(app=target or app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            return await c.get(path, headers=headers or {})

    return asyncio.run(go())


def assert_refused(response):
    """Every refusal looks the same, whatever the reason."""
    assert response.status_code == 401, response.text
    assert response.json() == {"detail": "Not authenticated"}
    assert response.headers["www-authenticate"] == "Bearer"


# ── A valid token ─────────────────────────────────────────


def test_a_valid_token_is_accepted():
    response = get(headers=bearer())
    assert response.status_code == 200 and response.json()["status"] == "running"


def test_the_principal_comes_from_the_token():
    principal = auth.verify_token(token(org_id=ORG.upper()))
    assert principal.user_id == USER
    assert principal.org_id == ORG  # canonical form
    # Keycloak's own default roles are dropped, VendorIQ's are kept
    assert principal.roles == {"analyst"}


def test_roles_are_optional_and_unknown_ones_ignored():
    assert auth.verify_token(token(drop=["roles"])).roles == frozenset()
    assert auth.verify_token(token(roles="analyst")).roles == frozenset()
    assert auth.verify_token(token(roles=["approver", 7, "root"])).roles == {"approver"}


def test_audience_may_be_a_single_string():
    assert get(headers=bearer(aud=settings.oidc_audience)).status_code == 200


def test_a_little_clock_skew_is_allowed():
    assert get(headers=bearer(exp=int(time.time()) - 10)).status_code == 200


def test_keys_are_cached_between_requests(jwks):
    for _ in range(3):
        assert get(headers=bearer()).status_code == 200
    assert jwks.fetches == 1


# ── Refused: 401 ──────────────────────────────────────────


def test_expired_token_is_401():
    past = int(time.time()) - auth.LEEWAY_SECONDS - 60
    assert_refused(get(headers=bearer(exp=past)))


def test_wrong_issuer_is_401():
    assert_refused(get(headers=bearer(iss="https://evil.test/realms/vendoriq")))
    # A prefix or another realm on the same host is not the issuer either
    assert_refused(get(headers=bearer(iss=settings.oidc_issuer + "-other")))


def test_wrong_audience_is_401():
    assert_refused(get(headers=bearer(aud=["account"])))
    assert_refused(get(headers=bearer(aud="vendoriq-web")))


def test_bad_signature_is_401():
    """Signed by a key that isn't Keycloak's, claiming Keycloak's kid."""
    impostor = new_key("test-key-1")
    assert_refused(get(headers=bearer(key=impostor)))


def test_tampered_payload_is_401():
    header, payload, signature = token().split(".")
    claims = json.loads(jwt.utils.base64url_decode(payload))
    claims["org_id"] = "0b000000-0000-4000-8000-00000000000b"
    forged = jwt.utils.base64url_encode(json.dumps(claims).encode()).decode()
    assert_refused(get(headers=bearer(f"{header}.{forged}.{signature}")))


@pytest.fixture
def clock(monkeypatch):
    """The JWKS client's monotonic clock, moved by hand (the cooldown)."""
    import types

    import jwt.jwks_client

    now = [1000.0]
    monkeypatch.setattr(
        jwt.jwks_client, "time", types.SimpleNamespace(monotonic=lambda: now[0])
    )

    def advance(seconds):
        now[0] += seconds

    return advance


def test_unknown_kid_is_401_after_one_refetch(jwks, clock):
    assert get(headers=bearer()).status_code == 200  # keys now cached
    clock(auth.JWKS_REFRESH_COOLDOWN + 1)
    stranger = new_key("not-in-the-jwks")
    assert_refused(get(headers=bearer(key=stranger)))
    assert jwks.fetches == 2  # the set was fetched again, in case of rotation
    # Within the cooldown another unknown kid doesn't refetch: a stream of
    # made-up kids can't turn into a stream of requests to Keycloak
    for n in range(5):
        assert_refused(get(headers=bearer(key=new_key(f"stranger-{n}"))))
    assert jwks.fetches == 2


def test_a_rotated_key_is_picked_up_without_a_restart(jwks, clock):
    assert get(headers=bearer()).status_code == 200
    rotated = new_key("test-key-2")
    jwks.keys = [rotated]  # Keycloak now publishes only the new key
    clock(auth.JWKS_REFRESH_COOLDOWN + 1)
    assert get(headers=bearer(key=rotated)).status_code == 200
    assert jwks.fetches == 2
    # The old key is gone from the refreshed set, so its tokens stop working
    assert_refused(get(headers=bearer()))


def test_a_key_rotated_within_the_cooldown_waits_for_it(jwks, clock):
    """The cost of the cooldown (ADR 0008): a token signed with a brand-new
    key in the seconds after a fetch is refused until the cooldown ends."""
    assert get(headers=bearer()).status_code == 200
    rotated = new_key("test-key-2")
    jwks.keys = [rotated]
    assert_refused(get(headers=bearer(key=rotated)))
    clock(auth.JWKS_REFRESH_COOLDOWN + 1)
    assert get(headers=bearer(key=rotated)).status_code == 200


def test_missing_org_id_is_401():
    assert_refused(get(headers=bearer(drop=["org_id"])))


@pytest.mark.parametrize("org_id", ["", "acme", "0a000000", 42, None, ["x"]])
def test_malformed_org_id_is_401(org_id):
    assert_refused(get(headers=bearer(org_id=org_id)))


@pytest.mark.parametrize("claim", ["exp", "iat", "iss", "aud", "sub"])
def test_a_missing_required_claim_is_401(claim):
    assert_refused(get(headers=bearer(drop=[claim])))


@pytest.mark.parametrize("typ", ["ID", "Refresh", None])
def test_only_access_tokens_are_accepted(typ):
    """An ID token (aud vendoriq-web, typ ID) or anything that isn't typed
    as an access token is refused, even with the right audience."""
    assert_refused(get(headers=bearer(typ=typ)))


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": ""},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer not-a-jwt"},
        {"Authorization": "Basic dXNlcjpwYXNz"},
        {"Authorization": "Invite some-invite-token"},
        {"Authorization": f"Token {token()}"},
    ],
    ids=["none", "empty", "no-token", "garbage", "basic", "invite", "other-scheme"],
)
def test_no_usable_bearer_token_is_401(headers):
    assert_refused(get(headers=headers))


def test_the_bearer_scheme_is_case_insensitive():
    assert get(headers={"Authorization": f"bearer {token()}"}).status_code == 200


def test_unsigned_token_is_401():
    unsigned = jwt.encode(
        {"iss": settings.oidc_issuer, "org_id": ORG}, None, algorithm="none"
    )
    assert_refused(get(headers=bearer(unsigned)))


def test_hmac_signed_token_is_401(jwks):
    """Algorithm confusion (HS256 keyed with something the attacker knows,
    such as the public key): only RS256 is accepted, whatever the secret."""
    from auth_tokens import SIGNING_KEY, claims

    forged = jwt.api_jws.PyJWS().encode(
        json.dumps(claims()).encode(),
        b"any-secret-at-least-32-bytes-long!!",
        algorithm="HS256",
        headers={"kid": SIGNING_KEY.kid},
    )
    assert_refused(get(headers=bearer(forged)))


# ── Keycloak unreachable: 503, not 401 ────────────────────


def test_unreachable_jwks_is_503(jwks):
    jwks.down = True
    response = get(headers=bearer())
    assert response.status_code == 503
    assert "www-authenticate" not in response.headers


def test_cached_keys_keep_working_while_keycloak_is_down(jwks):
    assert get(headers=bearer()).status_code == 200
    jwks.down = True
    assert get(headers=bearer()).status_code == 200


# ── What stays public ─────────────────────────────────────


def test_health_checks_need_no_token(db_url):
    assert get("/health").json() == {"status": "ok"}
    assert get("/api/v1/health").status_code == 200


def test_api_routes_need_a_token():
    for path in ("/api/v1/jobs", "/api/v1/evaluations", "/api/v1/engagements"):
        assert_refused(get(path))


# Every route that may be reached without a principal, by path and method.
# Adding one here is a security decision: say why in ADR 0008.
PUBLIC_ROUTES = {
    ("/health", "GET"),  # liveness, no data
    ("/api/v1/health", "GET"),  # readiness: database and Redis status
    ("/healthz", "GET"),  # liveness (ADR 0050)
    ("/readyz", "GET"),  # readiness: ok / down per dependency, no data
    ("/api/v1/portal", "GET"),  # vendor portal: the invite token (ADR 0005)
    ("/api/v1/portal/documents", "POST"),
    # The portal's own credential: an invite, or a vendor contact (ADR 0052)
    ("/api/v1/portal/documents/upload-url", "POST"),
    ("/api/v1/portal/documents/uploads/{upload_id}/complete", "POST"),
    ("/api/v1/portal/questionnaire", "GET"),
    ("/api/v1/portal/questionnaire/answers", "PUT"),
    # FastAPI's API docs
    ("/openapi.json", "GET"),
    ("/docs", "GET"),
    ("/docs/oauth2-redirect", "GET"),
    ("/redoc", "GET"),
}


def _calls(dependant):
    yield dependant.call
    for sub in dependant.dependencies:
        yield from _calls(sub)


def _guarded(dependencies, route) -> bool:
    calls = {d.dependency for d in dependencies}
    if isinstance(route, APIRoute):
        calls |= set(_calls(route.dependant))
    return auth.get_principal in calls


def walk(routes, prefix="", dependencies=()):
    """
    (path, method, guarded) for every route the app serves, hidden ones
    (include_in_schema=False) too. FastAPI 0.166 keeps included routers as
    wrappers holding the original router and the include's prefix and
    dependencies; anything not understood fails the test rather than being
    skipped.
    """
    for route in routes:
        inner = getattr(route, "original_router", None)
        if inner is not None:
            context = route.include_context
            yield from walk(
                inner.routes,
                prefix + context.prefix,
                (*dependencies, *context.dependencies),
            )
        elif isinstance(route, APIRoute | Route):
            guarded = _guarded(dependencies, route)
            for method in (route.methods or {"GET"}) - {"HEAD"}:
                yield prefix + route.path, method, guarded
        else:
            raise AssertionError(f"route of an unchecked kind: {route!r}")


def test_every_route_outside_the_allow_list_requires_a_principal():
    served = list(walk(app.routes))
    assert len(served) > 15  # the walk really found the API
    unguarded = {(path, method) for path, method, guarded in served if not guarded}
    assert unguarded - PUBLIC_ROUTES == set(), "routes without get_principal"
    # The allow-list holds nothing that isn't really a route any more
    assert PUBLIC_ROUTES - unguarded == set()


def test_every_guarded_route_answers_401_without_a_token():
    """The same, by behaviour: no route reads a body, a database or a path
    id before the token is checked."""
    for path, method, guarded in walk(app.routes):
        if not guarded:
            continue
        url = path.replace("{", "").replace("}", "")  # any id will do
        response = asyncio.run(_request(method, url))
        assert response.status_code == 401, (method, path, response.status_code)


async def _request(method, url):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        return await c.request(method, url, json={})


def test_the_allow_list_is_what_the_portal_flag_adds():
    """With the portal off its routes are gone, and nothing else is public."""
    from fastapi import FastAPI

    bare = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    off = settings.model_copy(update={"enable_vendor_portal": False})
    main_api.register_routes(bare, off)
    public = {(p, m) for p, m, guarded in walk(bare.routes) if not guarded}
    assert public == {
        ("/api/v1/health", "GET"),
        ("/healthz", "GET"),
        ("/readyz", "GET"),
    }


# ── The token never reaches logs or traces ────────────────


@pytest.fixture
def log_lines():
    buf = io.StringIO()
    configure_logging("INFO", "json", stream=buf)
    yield lambda: [json.loads(x) for x in buf.getvalue().splitlines() if x.strip()]
    structlog.contextvars.clear_contextvars()
    configure_logging(settings.log_level, settings.log_format)


def test_the_org_is_bound_to_log_lines_and_the_token_never_logged(log_lines):
    """Lines logged while a signed-in request is handled carry its org_id;
    neither a good nor a refused token appears anywhere."""
    from fastapi import FastAPI

    from app.log import get_logger

    probe = FastAPI()

    @probe.get("/probe")
    async def handler(principal: auth.CurrentPrincipal):
        get_logger("probe").info("probe.handled")
        return {}

    good, expired = token(), token(exp=int(time.time()) - 3600)
    assert get("/probe", bearer(good), target=probe).status_code == 200
    assert get("/probe", bearer(expired), target=probe).status_code == 401
    lines = log_lines()
    [handled] = [x for x in lines if x["event"] == "probe.handled"]
    assert handled["org_id"] == ORG
    [refused] = [x for x in lines if x["event"] == "auth.refused"]
    assert "Expired" in refused["reason"]
    text = json.dumps(lines)
    for secret in (good, expired):
        for part in secret.split("."):
            assert part not in text


def test_the_bearer_token_never_reaches_trace_attributes(monkeypatch):
    """Even with request-header capture switched on for every header (a
    common debug step), the Authorization header is redacted (2fe930b)."""
    monkeypatch.setenv("OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST", ".*")
    monkeypatch.delenv(telemetry.SANITIZE_ENV, raising=False)
    from fastapi import FastAPI

    traced = FastAPI()
    main_api.register_routes(traced, settings)
    traced.add_api_route("/", main_api.root, dependencies=main_api.SIGNED_IN)
    engine = create_async_engine("sqlite+aiosqlite://")
    spans = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(spans))
    telemetry.instrument(traced, engine, provider)
    secret = token()
    try:
        assert get(headers=bearer(secret), target=traced).status_code == 200
        assert get(headers=bearer(secret + "x"), target=traced).status_code == 401
    finally:
        telemetry.uninstrument(traced)
        asyncio.run(engine.dispose())

    finished = spans.get_finished_spans()
    attributes = [a for s in finished for a in s.attributes.items()]
    # Header capture really was on, and the header was recorded redacted
    captured = [v for k, v in attributes if k == "http.request.header.authorization"]
    assert captured and all("[REDACTED]" in str(v) for v in captured)
    values = " ".join(f"{k}={v}" for k, v in attributes)
    for part in secret.split("."):
        assert part not in values


# ── Configuration agrees with the realm (ADR 0006) ────────


def test_defaults_and_compose_match_the_keycloak_realm():
    from pathlib import Path

    import yaml

    from app.settings import Settings

    repo = Path(__file__).resolve().parents[2]
    realm = json.loads(
        (repo / "infra/keycloak/realm/vendoriq-realm.json").read_text(encoding="utf-8")
    )
    compose = yaml.safe_load((repo / "docker-compose.yml").read_text(encoding="utf-8"))
    keycloak = compose["services"]["keycloak"]["environment"]
    backend = compose["services"]["backend"]["environment"]
    issuer = f"{keycloak['KC_HOSTNAME']}/realms/{realm['realm']}"
    defaults = {
        name: field.default
        for name, field in Settings.model_fields.items()
        if name.startswith("oidc_")
    }

    assert defaults["oidc_issuer"] == issuer
    assert backend["OIDC_ISSUER"] == issuer
    clients = {c["clientId"] for c in realm["clients"]}
    assert defaults["oidc_audience"] in clients
    # Keys come from the same realm, inside the compose network
    assert backend["OIDC_JWKS_URL"] == (
        f"http://keycloak:8080/realms/{realm['realm']}/protocol/openid-connect/certs"
    )
    assert defaults["oidc_jwks_url"].startswith(issuer + "/")
