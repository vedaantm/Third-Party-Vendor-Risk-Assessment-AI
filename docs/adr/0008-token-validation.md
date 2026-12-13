# ADR 0008: How the API checks Keycloak access tokens

- **Status:** accepted
- **Date:** 2026-12-13
- **Phase:** 1, item 2

## Context

ADR 0006 put Keycloak in the stack. Its access tokens carry `org_id`, `roles`
and `aud: vendoriq-api`. Item 2 makes the API require them. Every request
except health checks and the vendor portal must come from a verified user,
and that user's `org_id` must come from the token alone.

The check runs on every request. It has to:

- be fast, so no call to Keycloak per request;
- survive Keycloak's key rotation without a restart;
- fail closed;
- never put the token where logs or traces can keep it.

## Decision

### Library

**PyJWT[crypto] 2.15.1** (MIT; `cryptography` is Apache-2.0/BSD). It is small
and widely used. It also ships `PyJWKClient`, which already does three things
we need:

- caches the JWKS;
- refetches it when a token names an unknown `kid`;
- limits those refetches with a cooldown.

Writing our own fetcher would duplicate that, with more room for mistakes.

`PyJWKClient` uses blocking `urllib`, so `get_principal` runs the whole check
in a worker thread (`asyncio.to_thread`). It never blocks the event loop.

### What a token must satisfy (`backend/app/auth.py`)

| Check | Rule | Why |
| --- | --- | --- |
| Header | `Authorization: Bearer <jwt>`, scheme case-insensitive | The standard. A missing header is 401, not FastAPI's default 403. |
| Algorithm | **RS256 only** | Keycloak's default. Pinning it blocks `none` and HS256 tokens keyed with the public key (algorithm confusion). |
| Key | The `kid` must be in the JWKS from `OIDC_JWKS_URL` | Signatures are checked against Keycloak's published keys only. |
| `iss` | Exactly `OIDC_ISSUER` | Another realm on the same Keycloak signs with different keys, but checking `iss` is cheap. |
| `aud` | Must *include* `OIDC_AUDIENCE` (`vendoriq-api`) | Keycloak also adds `account` (ADR 0006), so equality would fail. |
| `exp` | Not expired, with **30 s leeway** | Clock skew between containers. Access tokens last 5 minutes. |
| Required claims | `exp`, `iat`, `iss`, `aud`, `sub` | A token without them is malformed. |
| `typ` | Must be `Bearer` | Keycloak's ID tokens (`typ: ID`) are signed with the same key. They would fail `aud` anyway; this makes the rule explicit. |
| `org_id` | Present and a UUID; returned in canonical form | The tenant. Missing or malformed is 401, never a default org. |
| `roles` | Kept only if one of the seven VendorIQ roles | Keycloak adds `default-roles-vendoriq`, `offline_access` and `uma_authorization` (ADR 0006). |

The result is `Principal(user_id=sub, org_id, roles)`. `current_org_id()`
returns `principal.org_id`. `DEFAULT_ORG_ID` stays only as the backfill value:
the org of rows written before sign-in existed, for the tenant migrations
that follow. No request reads it.

### Keys and rotation

- The JWKS is cached for **5 minutes** (`JWKS_CACHE_SECONDS`).
- A token with an unknown `kid` refetches the set once. Refetches happen at
  most once per **30 seconds** (`JWKS_REFRESH_COOLDOWN`), so a stream of
  made-up `kid`s can't become a stream of requests to Keycloak.
- **The cost of the cooldown:** a token signed with a brand-new key within
  30 seconds of the last fetch is refused until the cooldown ends.
  Keycloak's rotation (add a new key, make it active, later disable the old
  one) makes that rare, and the web app treats the 401 as a reason to sign
  in again. `tests/test_auth.py` records this behaviour.
- **JWKS unreachable:** the answer is **503**, not 401. The token may be fine,
  and a 401 would make the browser throw away a good session. Keys already
  cached keep working while Keycloak is down.

### Failures look the same

Every refusal is `401 {"detail": "Not authenticated"}` with
`WWW-Authenticate: Bearer`, whatever the reason. The reason goes to the log as
`auth.refused` (for example `ExpiredSignatureError`). The token never goes to
the log.

### Which routes are public

- All routers are registered with `dependencies=[Depends(get_principal)]`,
  except these:
  - `/health` (liveness) and `/api/v1/health` (readiness: database and Redis
    status). Monitoring has no user.
  - The vendor portal, `GET /api/v1/portal` and `POST /api/v1/portal/documents`.
    It keeps its own credential, `Authorization: Invite <token>` (ADR 0005).
    The vendor has no Keycloak account. A portal request takes its `org_id`
    from the engagement its invite opens; invite hashes are unique across orgs.
  - FastAPI's API docs (`/docs`, `/redoc`, `/openapi.json`). They describe the
    API and hold no data. Turning them off outside local runs is a Phase 7
    deployment choice.
- `GET /` (name and version) needs a token like any other route. Monitoring
  uses `/health`.
- `tests/test_auth.py` walks every route the app serves, hidden ones
  included. It fails if a route outside the explicit `PUBLIC_ROUTES`
  allow-list has no `get_principal` in its dependencies. It also sends each
  guarded route a request without a token and expects 401: no route reads a
  body, a database or a path id first. Adding a public route means editing
  that list, and the list points here.

### Tokens stay out of logs and traces

- The request log records the method, path and status, never headers.
- `app/telemetry.py` (commit `2fe930b`) always redacts `Authorization`,
  `Proxy-Authorization`, `Cookie` and `Set-Cookie` from span attributes, even
  when request-header capture is on.
- A test signs in through the real routes with header capture on for every
  header. No part of the JWT shows up in the spans; the header is recorded
  as `[REDACTED]`. A second test checks the log lines for both an accepted
  and a refused token.
- `get_principal` binds `org_id` to the request's log context, so lines
  logged while handling a request say which tenant it was for.

### Frontend (`frontend/src/auth`)

- **oidc-client-ts 3.5.0** (Apache-2.0) with `vendoriq-web`:
  - authorization code + PKCE (S256), the only flow the client allows;
  - `scope: "openid profile"`, without `offline_access`, so no long-lived
    offline tokens.
- Tokens are kept in `sessionStorage`: per tab, gone when the tab closes,
  never in `localStorage` or cookies.
- `automaticSilentRenew` renews the 5-minute access token with the
  (single-use, rotating) refresh token before it expires.
- A failed renewal, an expired session, or a 401 from the API sends the
  user to sign in again. After sign-in they come back to the page they
  were on; only same-site paths are accepted, so a crafted `state` can't
  redirect elsewhere.
- The API client attaches `Authorization: Bearer <token>` to every call
  except `/portal` paths. `/portal` pages never ask for sign-in.
- A **Sign out** button does an RP-initiated logout (`id_token_hint`), which
  ends the Keycloak session too.

### Settings

| Setting | Default | Compose (backend container) |
| --- | --- | --- |
| `OIDC_ISSUER` | `http://localhost:8080/realms/vendoriq` | the same; it is what tokens say (`KC_HOSTNAME`) |
| `OIDC_AUDIENCE` | `vendoriq-api` | — |
| `OIDC_JWKS_URL` | `http://localhost:8080/realms/vendoriq/protocol/openid-connect/certs` | `http://keycloak:8080/...`, reached over the compose network |

The issuer and the JWKS host differ in compose, and that is intended.
`KC_HOSTNAME_BACKCHANNEL_DYNAMIC` (ADR 0006) lets the backend fetch keys from
`keycloak:8080` while tokens keep the browser-facing issuer. A test checks
that the defaults, the compose file and the realm file agree.

## Alternatives considered

- **Token introspection** (ask Keycloak about every token). It would see
  revocations at once, but it costs a network call per request, and the API
  would fail whenever Keycloak is down. A 5-minute access token bounds how
  long a revoked session keeps working; that is enough for now.
- **Authlib or python-jose.** Authlib is larger than we need. python-jose
  has had little maintenance and some past algorithm-handling CVEs.
- **Middleware instead of a dependency.** A dependency lets FastAPI show
  which routes are protected (OpenAPI security). The route-walk test can see
  it, and per-route exemptions like the portal stay explicit.
- **Tokens in memory only (frontend).** Safer against XSS reading storage,
  but every reload would mean a round trip to Keycloak. `sessionStorage` is
  the usual trade-off; a strict CSP (Phase 3/7) is the real XSS defence.

## Consequences

- Every API client now needs a token. The CI and test clients sign their own
  with a local key (`backend/tests/auth_tokens.py`). The JWKS stub replaces
  only the HTTP fetch, so PyJWT's caching and cooldown run as in production.
- Signing in is not yet authorization. Item 5 scopes `/evaluations` and
  `/jobs` by `org_id`; until then any signed-in user of any org can read
  them. Item 8 adds OpenFGA checks on top of roles.
  *Update (item 5):* done; see ADR 0009.
- Item 3 (tenant context, `SET LOCAL app.org_id`) can build on the
  `Principal` and the log binding added here.
- ADR 0006 suggested removing `offline_access` from the realm's default
  roles. The web app doesn't request that scope, so it gets no offline
  tokens. The realm change is still worth doing, but it isn't needed here.

## Verification

Live, on 2026-12-13, with `make up` (Keycloak 26.8.2). The four dev users from
`make keycloak-dev-users` were created with a throwaway password and deleted
afterwards. A script drove a browser-style sign-in for `acme-analyst` and
`globex-analyst`: authorization code + PKCE against `vendoriq-web`, TOTP
enrolled at first sign-in, then a TOTP code on the second sign-in.

- The access token had:
  - `iss` `http://localhost:8080/realms/vendoriq`;
  - `aud` `['vendoriq-api', 'account']`;
  - `typ` `Bearer`;
  - `sub` present;
  - the user's `org_id`;
  - the user's role, plus Keycloak's defaults (dropped by the API).
- `GET /api/v1/jobs`, `GET /api/v1/evaluations` and `GET /`: **200 with the
  token, 401 without it** (`WWW-Authenticate: Bearer`).
- Refused with 401:
  - the same token with a tampered signature;
  - the ID token sent as a bearer token.
- `/health` and `/api/v1/health` answer 200 without a token.
- With `ENABLE_VENDOR_PORTAL=true`:
  - Acme's analyst created an engagement (201).
  - The portal opened it with only the invite header (200).
  - Globex's analyst got **404** for Acme's engagement.
- The refresh-token grant on `vendoriq-web` worked; this is the
  silent-renewal path.
- From `http://localhost:5173`, Keycloak sends CORS headers for the browser
  calls the app makes:
  - discovery: `Access-Control-Allow-Origin: http://localhost:5173`;
  - token endpoint: the same.
- The API's preflight allows the `authorization` header.
- The built frontend bundle served on `:5173` holds the realm URL, the
  `vendoriq-web` client and `/auth/callback`.
- The backend container's logs held no JWT (`grep -c eyJ` → 0). Refusals
  were logged with their reason only.

Not verified live: clicking through the React app in a real browser. The
scripted sign-in drives the same Keycloak flow, and Vitest covers the app's
side of it.
