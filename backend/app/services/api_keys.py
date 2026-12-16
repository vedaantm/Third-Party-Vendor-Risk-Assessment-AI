# backend/app/services/api_keys.py
"""
API keys for integrations (Phase 1 item 10, ADR 0015)
=====================================================

A key looks like

    viq_3f9a1c2b_Jq0r…(43 characters)

- `viq_` says what it is, so a leaked key is easy to spot (secret scanners
  can match on it) and the API can tell it from a Keycloak token.
- the 8 hex characters after it are a public label; with `viq_` they form
  the `prefix` stored to tell keys apart in a list.
- the rest is 32 random bytes (secrets.token_urlsafe), the secret.

Only SHA-256 of the whole key is stored. The secret is random and long, so
a fast hash is enough: there is nothing to guess, unlike a password, and
a slow hash would only slow every request down.
"""

import hashlib
import re
import secrets

KEY_PREFIX = "viq_"
_LABEL_BYTES = 4
_SECRET_BYTES = 32
PREFIX_LENGTH = len(KEY_PREFIX) + _LABEL_BYTES * 2  # "viq_" + 8 hex

# viq_, 8 hex, _, the urlsafe secret (43 characters for 32 bytes)
_SHAPE = re.compile(r"^viq_[0-9a-f]{8}_[A-Za-z0-9_-]{43}$")


def looks_like_api_key(token: str) -> bool:
    """Whether a bearer token is meant as an API key (not a Keycloak JWT)."""
    return token.startswith(KEY_PREFIX)


def well_formed(key: str) -> bool:
    return bool(_SHAPE.match(key))


def new_key() -> str:
    return f"{KEY_PREFIX}{secrets.token_hex(_LABEL_BYTES)}_{secrets.token_urlsafe(_SECRET_BYTES)}"


def key_hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def prefix_of(key: str) -> str:
    return key[:PREFIX_LENGTH]
