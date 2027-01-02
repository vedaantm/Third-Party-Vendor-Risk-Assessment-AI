# backend/app/auth.py
"""
Who is calling: Keycloak access tokens checked in the API (ADR 0008)
======================================================================

Every API route depends on get_principal, except /health and the vendor
portal (ADR 0005), whose invite token is its own credential. The token
arrives as `Authorization: Bearer <jwt>` and must:

    - be signed with RS256 by a key in Keycloak's JWKS (OIDC_JWKS_URL);
      keys are cached, and an unknown kid fetches the set again, at most
      once per JWKS_REFRESH_COOLDOWN seconds, so rotation needs no restart;
    - carry exactly OIDC_ISSUER as iss and include OIDC_AUDIENCE in aud;
    - not be expired (exp, with LEEWAY_SECONDS for clock skew) and be an
      access token (typ "Bearer"), not an ID or refresh token;
    - carry sub and an org_id that is a UUID.

Anything else is a 401 with `WWW-Authenticate: Bearer` and the same body,
so a caller learns nothing about why; the reason is logged, never the
token. If the JWKS can't be fetched the answer is 503, not 401: the token
may be fine, and the browser shouldn't throw away a good session.

org_id comes only from the token. Keycloak lets only an admin set the
attribute behind it (ADR 0006). get_principal also makes it the request's
tenant context (app/db/tenant.py, ADR 0011), which every repository reads.
"""

import asyncio
import uuid
from dataclasses import dataclass
from functools import lru_cache
from typing import Annotated, Any

import jwt
import structlog
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import tenant
from app.db.database import get_db
from app.db.models import API_KEY_PERMISSIONS
from app.db.repositories import use_api_key
from app.log import get_logger
from app.services import api_keys
from app.settings import settings

log = get_logger(__name__)

ALGORITHMS = ["RS256"]  # Keycloak's default; never "none" or HS*
LEEWAY_SECONDS = 30
JWKS_CACHE_SECONDS = 300
JWKS_REFRESH_COOLDOWN = 30  # an unknown kid refetches at most this often
JWKS_TIMEOUT_SECONDS = 5
ACCESS_TOKEN_TYPE = "Bearer"  # Keycloak's typ claim on access tokens

# The roles VendorIQ knows (ADR 0006). Keycloak's own default roles
# (default-roles-vendoriq, offline_access, uma_authorization) are dropped.
VENDORIQ_ROLES = frozenset(
    {
        "org_admin",
        "risk_manager",
        "analyst",
        "approver",
        "viewer",
        "auditor",
        "vendor_contact",
    }
)


@dataclass(frozen=True)
class Principal:
    user_id: str
    org_id: str
    roles: frozenset[str]
    # When the user last entered their password (and TOTP): the token's
    # auth_time, Unix seconds; None if absent. Step-up checks it (ADR 0014).
    auth_time: int | None = None
    # For showing who did something; never used to decide anything
    display_name: str | None = None
    # Set when the caller is an integration's API key, not a person
    # (ADR 0015). user_id is then "api_key:<id>", roles is empty, and
    # key_grants holds what the key was given (app.authz.KEY_GRANTS).
    api_key_id: str | None = None
    key_grants: frozenset[str] = frozenset()


class _Unauthorized(Exception):
    """Internal: why a token was refused (logged, never sent)."""


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=401,
        detail="Not authenticated",
        headers={"WWW-Authenticate": "Bearer"},
    )


@lru_cache
def jwks_client() -> jwt.PyJWKClient:
    """One cached JWKS client per process (keys, kid lookups, cooldown)."""
    return jwt.PyJWKClient(
        settings.oidc_jwks_url,
        cache_jwk_set=True,
        lifespan=JWKS_CACHE_SECONDS,
        cooldown_duration=JWKS_REFRESH_COOLDOWN,
        timeout=JWKS_TIMEOUT_SECONDS,
    )


def _signing_key(token: str) -> Any:
    try:
        return jwks_client().get_signing_key_from_jwt(token).key
    except jwt.PyJWKClientConnectionError:
        raise  # Keycloak unreachable: 503, handled by the caller
    except (jwt.PyJWKClientError, jwt.DecodeError) as e:
        # No kid, an unknown kid even after a refresh, or a header that
        # isn't a JWT at all
        raise _Unauthorized(f"signing key: {e}") from None


def _org_id(claims: dict[str, Any]) -> str:
    raw = claims.get("org_id")
    if not isinstance(raw, str):
        raise _Unauthorized("org_id missing")
    try:
        return str(uuid.UUID(raw))
    except ValueError:
        raise _Unauthorized("org_id malformed") from None


def verify_token(token: str) -> Principal:
    """The principal behind an access token, or _Unauthorized (sync: the
    JWKS fetch blocks, so get_principal runs this in a thread)."""
    key = _signing_key(token)
    try:
        claims = jwt.decode(
            token,
            key,
            algorithms=ALGORITHMS,
            audience=settings.oidc_audience,
            issuer=settings.oidc_issuer,
            leeway=LEEWAY_SECONDS,
            options={"require": ["exp", "iat", "iss", "aud", "sub"]},
        )
    except jwt.InvalidTokenError as e:
        raise _Unauthorized(f"{type(e).__name__}: {e}") from None
    if claims.get("typ") != ACCESS_TOKEN_TYPE:
        raise _Unauthorized("not an access token")
    sub = claims.get("sub")
    if not isinstance(sub, str) or not sub:
        raise _Unauthorized("sub malformed")
    roles = claims.get("roles")
    known = (
        frozenset(r for r in roles if isinstance(r, str)) & VENDORIQ_ROLES
        if isinstance(roles, list)
        else frozenset()
    )
    auth_time = claims.get("auth_time")
    name = claims.get("name") or claims.get("preferred_username")
    return Principal(
        user_id=sub,
        org_id=_org_id(claims),
        roles=known,
        # bool is an int in Python; refuse it like any other non-number
        auth_time=auth_time
        if isinstance(auth_time, int) and not isinstance(auth_time, bool)
        else None,
        display_name=name[:255] if isinstance(name, str) and name else None,
    )


# auto_error=False: a missing header gets our 401 (FastAPI's is a 403)
_bearer = HTTPBearer(
    auto_error=False, description="Keycloak access token, or an API key (viq_…)"
)


async def _api_key_principal(key: str, db: AsyncSession) -> Principal:
    """
    An integration's key (ADR 0015): known, not revoked, and only what it
    was given. Its org comes from the key's row, never from the request.
    """
    if not api_keys.well_formed(key):
        log.info("auth.refused", reason="malformed api key")
        raise _unauthorized()
    usable = await use_api_key(db, api_keys.key_hash(key))
    if usable is None:
        log.info("auth.refused", reason="unknown or revoked api key")
        raise _unauthorized()
    principal = Principal(
        user_id=f"api_key:{usable.id}",
        org_id=usable.org_id,
        roles=frozenset(),
        api_key_id=usable.id,
        key_grants=frozenset(usable.permissions) & frozenset(API_KEY_PERMISSIONS),
    )
    structlog.contextvars.bind_contextvars(
        org_id=principal.org_id, api_key_id=usable.id
    )
    # The lookup's transaction began without an org: tell it now (ADR 0011)
    await tenant.enter_org(db, principal.org_id)
    return principal


async def verified_person(token: str) -> Principal:
    """
    The person behind a Keycloak access token: 401 if it isn't valid, 503
    if Keycloak's keys can't be fetched. Binds no org: get_principal does,
    and the vendor portal enters the contact's engagement org itself.
    """
    try:
        return await asyncio.to_thread(verify_token, token)
    except _Unauthorized as e:
        log.info("auth.refused", reason=str(e))
        raise _unauthorized() from None
    except jwt.PyJWKClientConnectionError as e:
        log.warning("auth.jwks_unavailable", error=str(e))
        raise HTTPException(
            status_code=503, detail="Sign-in is unavailable; try again shortly"
        ) from None


async def get_principal(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> Principal:
    """The verified caller, or 401. See the module docstring."""
    if credentials is None or credentials.scheme.lower() != "bearer":
        log.info("auth.refused", reason="no bearer token")
        raise _unauthorized()
    if api_keys.looks_like_api_key(credentials.credentials):
        return await _api_key_principal(credentials.credentials, db)
    principal = await verified_person(credentials.credentials)
    structlog.contextvars.bind_contextvars(org_id=principal.org_id)
    # The org every repository in this request uses (ADR 0011)
    tenant.bind_org(principal.org_id)
    return principal


CurrentPrincipal = Annotated[Principal, Depends(get_principal)]


def current_org_id(principal: CurrentPrincipal) -> str:
    """The caller's org, from the verified token only."""
    return principal.org_id


OrgId = Annotated[str, Depends(current_org_id)]
