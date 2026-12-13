# ADR 0006: Keycloak as the identity provider, with the realm kept in the repo

- **Status:** accepted
- **Date:** 2026-11-19
- **Phase:** 1, item 1

## Context

Phase 1 makes VendorIQ multi-tenant. Every request must carry a verified
`org_id`, taken from the token and never from the request body. That needs an
OpenID Connect provider that:

- is free and self-hostable (CLAUDE.md allows only free / open-source tools);
- runs in the local Compose stack, so development needs no cloud account;
- supports authorization code + PKCE for the browser app, TOTP multi-factor
  auth, and custom claims.

Keycloak (Apache 2.0, a CNCF project) meets all three.

## Decision

- **Compose:** a `keycloak` service runs `quay.io/keycloak/keycloak:26.8.1`,
  pinned by digest. It listens on `127.0.0.1:8080` only, and the admin
  password defaults to a local-only throwaway, like Postgres's.
- **Realm as code:** `infra/keycloak/realm/vendoriq-realm.json` is imported on
  first start. Keycloak never overwrites an existing realm, so after changing
  the file, delete the `keycloak_data` volume (the steps are in
  docker-compose.yml). `tests/test_keycloak_realm.py` checks the security
  settings offline.
- **Clients:**
  - `vendoriq-web`, the React app: a public client that can use only
    authorization code + PKCE (S256). Implicit, password, device and service
    account grants are all off. Redirects go only to `http://localhost:5173`.
  - `vendoriq-api`, the FastAPI backend: the `aud` of access tokens. It can't
    obtain tokens itself, and no secret is committed.
- **Claims:** access tokens carry:
  - `org_id`, from a user attribute;
  - `roles`, a flat list of realm roles;
  - `aud: vendoriq-api`.
- **`org_id` is admin-only:** the declarative user profile lets only an admin
  set or change it, and requires it for every user an admin creates.
  Unmanaged attributes are off. A user who could edit their own `org_id` from
  the account console could move into another tenant.
- **Roles:** the seven roles in the plan are realm roles. They are coarse
  labels; fine-grained checks come from OpenFGA in item 8.
- **MFA:** `CONFIGURE_TOTP` is a default required action, so every new user
  enrols TOTP at first sign-in. After that, the browser flow's conditional
  OTP step asks for a code on every sign-in. The `delete_credential` action is
  off, so users can't remove their own TOTP. An admin can reset it.
- **Hardening:**
  - no self-registration;
  - brute-force lockout after 5 failures;
  - passwords of at least 12 characters, with history;
  - 5-minute access tokens;
  - refresh tokens rotate and are single-use.
- **Dev users:** `make keycloak-dev-users` creates four users in two
  organisations: Acme (`0a000000-…-00000000000a`), with an admin, an analyst
  and an approver, and Globex (`0b000000-…-00000000000b`), with an analyst.
  The password comes from `DEV_USER_PASSWORD` and is never stored in the repo.
- **Issuer:** `KC_HOSTNAME=http://localhost:8080` fixes the `iss` claim, and
  `KC_HOSTNAME_BACKCHANNEL_DYNAMIC` lets the backend container reach Keycloak
  at `http://keycloak:8080` while still validating that issuer (item 2).

## Consequences

- Dev mode stores data in embedded H2 and serves plain HTTP. That is fine on
  one machine, never for a shared deployment. A deployment runs `start`
  (production mode) with TLS and Postgres. Phase 7 covers this.
- Conditional OTP relies on every user having enrolled. Users created later
  enrol at their first sign-in, because the required action is a default.
  A stricter option is a custom browser flow with OTP marked REQUIRED.
  Revisit it if an import path ever creates users that skip required actions.
- An `org_id` attribute means one organisation per user. Keycloak's
  Organizations feature, or memberships in our database, is the way to allow
  users in several orgs. That is deferred until a client needs it.
- Keycloak adds about 500 MB of memory to `make up`.

## Verification

A live run on 2026-12-03 (Keycloak 26.8.1, dev users from
`make keycloak-dev-users`) drove a browser-style sign-in end to end:

- After the password, the first sign-in redirects to the forced
  `CONFIGURE_TOTP` step; enrolling TOTP completes it.
- The code-for-token exchange with PKCE returns an access token with:
  - `iss` `http://localhost:8080/realms/vendoriq`;
  - `azp` `vendoriq-web`;
  - `aud` containing `vendoriq-api`;
  - the user's `org_id`;
  - `roles` including the assigned role.
- A second sign-in from a fresh session asks for a TOTP code after the
  password, and succeeds with it.
- Requests that Keycloak refuses:
  - an authorization request without PKCE: `invalid_request`;
  - the password grant on `vendoriq-web`: `unauthorized_client`;
  - a signed-in user setting their own `org_id` through the account API:
    `400 error-user-attribute-read-only`, with the stored value unchanged.
    The user can't see the attribute at all.

Notes for item 2 (FastAPI validation):

- `aud` also contains `account`, so check for `vendoriq-api`, not equality.
- `roles` also contains Keycloak's default roles (`default-roles-vendoriq`,
  `offline_access`, `uma_authorization`). Map only the seven VendorIQ roles
  and ignore the rest.
- Removing `offline_access` from the default roles would stop the browser
  app from asking for non-expiring offline tokens. Worth doing with item 2.
- Keycloak sets its login cookies `Secure`. Browsers send them on
  `http://localhost`, but non-browser HTTP clients may not, so a scripted
  login has to carry them itself.
