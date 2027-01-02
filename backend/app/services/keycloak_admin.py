# backend/app/services/keycloak_admin.py
"""
Vendor contacts as Keycloak users (Phase 5 item 1, ADR 0052).

An analyst invites a contact by email. This module, through Keycloak's
admin REST API, as the confidential client KEYCLOAK_ADMIN_CLIENT_ID (a
service account holding realm-management's manage-users and view-users):

  1. finds the user with that email, or creates one, enabled, with the
     client's org in the org_id attribute (the token's org_id claim);
  2. gives them the realm role vendor_contact;
  3. sends Keycloak's "set your password" email (execute-actions-email),
     which brings them back to the portal once done.

It never changes a user it didn't make a vendor contact: an existing user
with any other VendorIQ role (an analyst, an admin), or a contact in
another org, is refused (ContactConflict), so inviting an email can't
take over or move someone's account.

Which engagement the contact may answer for is not kept in Keycloak but
in engagement_contacts (the database decides, under row-level security);
revoking removes the role again, best effort, and signs the user out.
"""

from dataclasses import dataclass
from typing import Any

import httpx

from app.authz import ORG_ROLES
from app.log import get_logger
from app.settings import settings

log = get_logger(__name__)

CONTACT_ROLE = "vendor_contact"
# How long the set-password link works: Keycloak's default is 12 hours
ACTIONS_LIFESPAN_SECONDS = 3 * 24 * 3600
REQUIRED_ACTIONS = ["UPDATE_PASSWORD"]


class AdminUnavailable(RuntimeError):
    """Keycloak's admin API can't be used now (unset, down, refused): 503."""


class ContactConflict(RuntimeError):
    """The email belongs to someone who can't be made this org's contact: 409."""


@dataclass(frozen=True)
class ContactUser:
    user_id: str
    created: bool


def enabled() -> bool:
    return settings.keycloak_admin_client_secret is not None


class KeycloakAdmin:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.base = settings.keycloak_admin_url.rstrip("/")
        self.realm = settings.keycloak_realm
        self._transport = transport

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base,
            timeout=settings.keycloak_timeout_seconds,
            transport=self._transport,
        )

    async def _token(self, client: httpx.AsyncClient) -> str:
        secret = settings.keycloak_admin_client_secret
        if secret is None:
            raise AdminUnavailable("KEYCLOAK_ADMIN_CLIENT_SECRET is not set")
        response = await client.post(
            f"/realms/{self.realm}/protocol/openid-connect/token",
            data={
                "grant_type": "client_credentials",
                "client_id": settings.keycloak_admin_client_id,
                "client_secret": secret.get_secret_value(),
            },
        )
        if response.status_code != 200:
            raise AdminUnavailable(f"token request refused ({response.status_code})")
        return str(response.json()["access_token"])

    async def _call(
        self, client: httpx.AsyncClient, token: str, method: str, path: str, **kw: Any
    ) -> httpx.Response:
        response = await client.request(
            method,
            f"/admin/realms/{self.realm}{path}",
            headers={"Authorization": f"Bearer {token}"},
            **kw,
        )
        if response.status_code >= 500 or response.status_code in (401, 403):
            raise AdminUnavailable(
                f"{method} {path.split('?')[0]}: {response.status_code}"
            )
        return response

    async def _find(
        self, client: httpx.AsyncClient, token: str, email: str
    ) -> dict[str, Any] | None:
        found = await self._call(
            client, token, "GET", "/users", params={"email": email, "exact": "true"}
        )
        users = [u for u in found.json() if (u.get("email") or "").lower() == email]
        return users[0] if users else None

    async def _realm_roles(
        self, client: httpx.AsyncClient, token: str, user_id: str
    ) -> set[str]:
        response = await self._call(
            client, token, "GET", f"/users/{user_id}/role-mappings/realm/composite"
        )
        return {r["name"] for r in response.json()}

    async def ensure_contact(
        self, email: str, org_id: str, first_name: str | None, last_name: str | None
    ) -> ContactUser:
        """The contact's Keycloak user id, made or found. ContactConflict, AdminUnavailable."""
        email = email.strip().lower()
        try:
            async with self._client() as client:
                token = await self._token(client)
                user = await self._find(client, token, email)
                created = user is None
                if user is None:
                    body: dict[str, Any] = {
                        "username": email,
                        "email": email,
                        "enabled": True,
                        "emailVerified": False,
                        "attributes": {"org_id": [org_id]},
                        "requiredActions": REQUIRED_ACTIONS,
                    }
                    if first_name:
                        body["firstName"] = first_name
                    if last_name:
                        body["lastName"] = last_name
                    made = await self._call(client, token, "POST", "/users", json=body)
                    if made.status_code == 409:
                        raise ContactConflict("a user with this email already exists")
                    if made.status_code != 201:
                        raise AdminUnavailable(f"user not created ({made.status_code})")
                    user_id = made.headers["Location"].rstrip("/").rsplit("/", 1)[-1]
                else:
                    user_id = str(user["id"])
                    roles = await self._realm_roles(client, token, user_id)
                    if roles & ORG_ROLES:
                        raise ContactConflict("this email belongs to a VendorIQ user")
                    their_org = (user.get("attributes") or {}).get("org_id") or []
                    if their_org != [org_id]:
                        raise ContactConflict(
                            "this email is a vendor contact for another organisation"
                        )
                role = await self._call(client, token, "GET", f"/roles/{CONTACT_ROLE}")
                if role.status_code != 200:
                    raise AdminUnavailable("the vendor_contact role is missing")
                mapped = await self._call(
                    client,
                    token,
                    "POST",
                    f"/users/{user_id}/role-mappings/realm",
                    json=[role.json()],
                )
                if mapped.status_code not in (200, 204):
                    raise AdminUnavailable(f"role not assigned ({mapped.status_code})")
                return ContactUser(user_id=user_id, created=created)
        except httpx.HTTPError as e:
            raise AdminUnavailable(
                f"Keycloak unreachable ({type(e).__name__})"
            ) from None

    async def send_setup_email(self, user_id: str, redirect_uri: str) -> None:
        """Keycloak's set-password email, returning to redirect_uri. AdminUnavailable."""
        try:
            async with self._client() as client:
                token = await self._token(client)
                sent = await self._call(
                    client,
                    token,
                    "PUT",
                    f"/users/{user_id}/execute-actions-email",
                    params={
                        "client_id": settings.keycloak_contact_client_id,
                        "redirect_uri": redirect_uri,
                        "lifespan": str(ACTIONS_LIFESPAN_SECONDS),
                    },
                    json=REQUIRED_ACTIONS,
                )
                if sent.status_code not in (200, 204):
                    raise AdminUnavailable(f"email not sent ({sent.status_code})")
        except httpx.HTTPError as e:
            raise AdminUnavailable(
                f"Keycloak unreachable ({type(e).__name__})"
            ) from None

    async def revoke_contact(self, user_id: str) -> None:
        """Take the role away and end their sessions. AdminUnavailable."""
        try:
            async with self._client() as client:
                token = await self._token(client)
                role = await self._call(client, token, "GET", f"/roles/{CONTACT_ROLE}")
                if role.status_code == 200:
                    await self._call(
                        client,
                        token,
                        "DELETE",
                        f"/users/{user_id}/role-mappings/realm",
                        json=[role.json()],
                    )
                await self._call(client, token, "POST", f"/users/{user_id}/logout")
        except httpx.HTTPError as e:
            raise AdminUnavailable(
                f"Keycloak unreachable ({type(e).__name__})"
            ) from None


_transport: httpx.AsyncBaseTransport | None = None  # tests put a MockTransport here


def admin() -> KeycloakAdmin:
    return KeycloakAdmin(_transport)
