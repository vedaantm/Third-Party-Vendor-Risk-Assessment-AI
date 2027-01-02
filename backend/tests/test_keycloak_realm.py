"""The committed Keycloak realm (infra/keycloak/realm) keeps its security settings.

These read the realm export and docker-compose.yml, so they run offline.
The live behaviour (sign-in, TOTP enrolment, token claims, the read-only
org_id) was checked against a running Keycloak on 2026-12-03; the results
are in docs/adr/0006-identity-provider.md.
"""

import json
import pathlib
import re

import pytest
import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
REALM_FILE = REPO / "infra" / "keycloak" / "realm" / "vendoriq-realm.json"

# A release (26.8.1) or a rebuild of one (26.8.2-4), always pinned by digest.
KEYCLOAK_IMAGE = re.compile(
    r"quay\.io/keycloak/keycloak:\d+\.\d+\.\d+(-\d+)?@sha256:[0-9a-f]{64}"
)

PLAN_ROLES = {
    "org_admin",
    "risk_manager",
    "analyst",
    "approver",
    "viewer",
    "auditor",
    "vendor_contact",
}


@pytest.fixture(scope="module")
def realm():
    return json.loads(REALM_FILE.read_text(encoding="utf-8"))


def _client(realm, client_id):
    return next(c for c in realm["clients"] if c["clientId"] == client_id)


def _mapper(client, name):
    return next(m for m in client["protocolMappers"] if m["name"] == name)


def _user_profile(realm):
    (component,) = realm["components"]["org.keycloak.userprofile.UserProfileProvider"]
    return json.loads(component["config"]["kc.user.profile.config"][0])


def test_spa_is_a_public_client_with_pkce_and_no_other_grant(realm):
    spa = _client(realm, "vendoriq-web")
    assert spa["publicClient"] is True
    assert spa["standardFlowEnabled"] is True
    assert spa["implicitFlowEnabled"] is False
    assert spa["directAccessGrantsEnabled"] is False  # no password grant
    assert spa["serviceAccountsEnabled"] is False
    assert spa["attributes"]["pkce.code.challenge.method"] == "S256"
    assert spa["attributes"]["oauth2.device.authorization.grant.enabled"] == "false"


def test_spa_redirects_only_to_the_local_frontend(realm):
    spa = _client(realm, "vendoriq-web")
    assert spa["redirectUris"] == ["http://localhost:5173/*"]
    assert spa["webOrigins"] == ["http://localhost:5173"]
    assert "*" not in spa["webOrigins"] + spa["redirectUris"]


def test_api_client_obtains_no_tokens_and_ships_no_secret(realm):
    api = _client(realm, "vendoriq-api")
    assert api["publicClient"] is False
    for flow in (
        "standardFlowEnabled",
        "implicitFlowEnabled",
        "directAccessGrantsEnabled",
        "serviceAccountsEnabled",
    ):
        assert api[flow] is False, flow
    assert "secret" not in api  # Keycloak generates one; none is committed
    # The one exception is the admin client, whose secret is read from the
    # environment at import; the default only works on a local stack.
    secrets = {c["clientId"]: c["secret"] for c in realm["clients"] if "secret" in c}
    assert secrets == {
        "vendoriq-admin": "${VENDORIQ_ADMIN_CLIENT_SECRET:vendoriq-admin-local}"
    }


def test_admin_client_may_only_manage_users(realm):
    admin = _client(realm, "vendoriq-admin")
    assert admin["publicClient"] is False
    assert admin["serviceAccountsEnabled"] is True
    assert admin["standardFlowEnabled"] is False
    assert admin["fullScopeAllowed"] is False
    account = next(
        u for u in realm["users"] if u.get("serviceAccountClientId") == "vendoriq-admin"
    )
    assert "realmRoles" not in account or not set(account["realmRoles"]) - {
        "default-roles-vendoriq"
    }
    assert set(account["clientRoles"]) == {"realm-management"}
    assert set(account["clientRoles"]["realm-management"]) == {
        "manage-users",
        "view-users",
        "view-realm",
    }


def test_access_tokens_carry_audience_org_id_and_roles(realm):
    spa = _client(realm, "vendoriq-web")
    audience = _mapper(spa, "audience vendoriq-api")["config"]
    assert audience["included.client.audience"] == "vendoriq-api"
    assert audience["access.token.claim"] == "true"

    org = _mapper(spa, "org_id")
    assert org["protocolMapper"] == "oidc-usermodel-attribute-mapper"
    assert org["config"]["user.attribute"] == "org_id"
    assert org["config"]["claim.name"] == "org_id"
    assert org["config"]["access.token.claim"] == "true"
    assert org["config"]["multivalued"] == "false"

    roles = _mapper(spa, "roles")
    assert roles["protocolMapper"] == "oidc-usermodel-realm-role-mapper"
    assert roles["config"]["claim.name"] == "roles"
    assert roles["config"]["access.token.claim"] == "true"


def test_only_an_admin_can_set_a_users_org_id(realm):
    profile = _user_profile(realm)
    org = next(a for a in profile["attributes"] if a["name"] == "org_id")
    assert org["permissions"]["edit"] == ["admin"]
    assert org["required"] == {"roles": ["admin"]}
    assert re.fullmatch(
        org["validations"]["pattern"]["pattern"], "0a000000-0000-4000-8000-00000000000a"
    )
    # Unmanaged attributes stay off, so nothing else can smuggle in a claim
    assert "unmanagedAttributePolicy" not in profile


def test_every_user_must_enrol_totp_and_cannot_remove_it(realm):
    actions = {a["alias"]: a for a in realm["requiredActions"]}
    totp = actions["CONFIGURE_TOTP"]
    assert totp["enabled"] and totp["defaultAction"]
    assert actions["delete_credential"]["enabled"] is False
    assert realm["otpPolicyType"] == "totp"


def test_roles_match_the_plan(realm):
    assert {r["name"] for r in realm["roles"]["realm"]} == PLAN_ROLES


def test_realm_hardening(realm):
    assert realm["registrationAllowed"] is False
    assert realm["bruteForceProtected"] is True
    assert realm["sslRequired"] in ("external", "all")
    assert "length(12)" in realm["passwordPolicy"]
    assert realm["accessTokenLifespan"] <= 300
    assert realm["revokeRefreshToken"] is True


def test_compose_runs_a_pinned_keycloak_on_localhost_only():
    compose = yaml.safe_load((REPO / "docker-compose.yml").read_text(encoding="utf-8"))
    kc = compose["services"]["keycloak"]
    assert KEYCLOAK_IMAGE.fullmatch(kc["image"])
    assert kc["ports"] == ["127.0.0.1:8080:8080"]
    assert "--import-realm" in kc["command"]
    assert "./infra/keycloak/realm:/opt/keycloak/data/import:ro" in kc["volumes"]
    assert kc["environment"]["KC_HOSTNAME"] == "http://localhost:8080"


DIGEST = "@sha256:" + "a" * 64


@pytest.mark.parametrize("tag", ["26.8.1", "26.8.2-4"])
def test_image_pattern_accepts_releases_and_rebuilds(tag):
    assert KEYCLOAK_IMAGE.fullmatch(f"quay.io/keycloak/keycloak:{tag}{DIGEST}")


@pytest.mark.parametrize(
    "image",
    [
        "quay.io/keycloak/keycloak:26.8.1",  # no digest
        f"quay.io/keycloak/keycloak:latest{DIGEST}",
        f"quay.io/keycloak/keycloak:nightly{DIGEST}",
        f"quay.io/keycloak/keycloak:26.8{DIGEST}",
        f"quay.io/keycloak/keycloak:26.8.2-rc1{DIGEST}",
        f"docker.io/keycloak/keycloak:26.8.1{DIGEST}",
    ],
)
def test_image_pattern_rejects_unpinned_or_unknown_tags(image):
    assert not KEYCLOAK_IMAGE.fullmatch(image)


def test_seed_script_takes_passwords_from_the_environment():
    script = (REPO / "infra" / "keycloak" / "seed-dev-users.sh").read_text(
        encoding="utf-8"
    )
    assert '"${DEV_USER_PASSWORD:?' in script
    assert '--new-password "$DEV_USER_PASSWORD"' in script
    assert not re.search(r"--password ['\"]?[A-Za-z0-9]", script)
