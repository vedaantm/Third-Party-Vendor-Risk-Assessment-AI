"""
Test access tokens, signed with RSA keys generated here (no Keycloak, no
network). conftest's autouse `jwks` fixture serves the public half of
SIGNING_KEY as the JWKS that app/auth.py fetches.

    headers=bearer()                       # a valid token for ORG
    headers=bearer(org_id=OTHER_ORG)       # another tenant
    headers=bearer(exp=past)               # any claim overridden
    headers=bearer(drop=["org_id"])        # any claim removed
"""

import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from app.settings import settings

# Not DEFAULT_ORG_ID: a test that passes only because the app still used
# the backfill org would hide exactly the bug these tokens exist to catch.
ORG = "0a000000-0000-4000-8000-00000000000a"
OTHER_ORG = "0b000000-0000-4000-8000-00000000000b"
USER = "11111111-1111-4111-8111-111111111111"


@dataclass
class Key:
    kid: str
    private: Any = field(repr=False)

    def jwk(self) -> dict[str, Any]:
        public = jwt.algorithms.RSAAlgorithm.to_jwk(
            self.private.public_key(), as_dict=True
        )
        return {**public, "kid": self.kid, "use": "sig", "alg": "RS256"}


def new_key(kid: str | None = None) -> Key:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return Key(kid=kid or uuid.uuid4().hex, private=private)


SIGNING_KEY = new_key("test-key-1")


def jwks(*keys: Key) -> dict[str, Any]:
    return {"keys": [k.jwk() for k in keys or (SIGNING_KEY,)]}


def claims(**overrides: Any) -> dict[str, Any]:
    now = int(time.time())
    base = {
        "iss": settings.oidc_issuer,
        "aud": [settings.oidc_audience, "account"],  # like Keycloak's
        "sub": USER,
        "typ": "Bearer",
        "azp": "vendoriq-web",
        "iat": now,
        "exp": now + 300,
        "auth_time": now,  # Keycloak's "basic" scope adds it; step-up reads it
        "org_id": ORG,
        "roles": ["analyst", "default-roles-vendoriq", "offline_access"],
    }
    return {**base, **overrides}


def token(
    *, key: Key | None = None, drop: list[str] | tuple[str, ...] = (), **overrides: Any
) -> str:
    body = claims(**overrides)
    for name in drop:
        body.pop(name, None)
    key = key or SIGNING_KEY
    return jwt.encode(body, key.private, algorithm="RS256", headers={"kid": key.kid})


def bearer(raw: str | None = None, **kwargs: Any) -> dict[str, str]:
    """An Authorization header with a test token (or `raw` as the token)."""
    return {"Authorization": f"Bearer {raw if raw is not None else token(**kwargs)}"}
