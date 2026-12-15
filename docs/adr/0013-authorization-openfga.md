# ADR 0013: Authorization with OpenFGA

- **Status:** accepted
- **Date:** 2026-12-15
- **Phase:** 1, item 8

## Context

Since items 2–7, every request carries a verified user, org and set of
roles, and both the repositories and row-level security keep each org's
data apart. Nothing used the roles. Within an org, any signed-in user could
do anything: a `viewer` could start evaluations and invite vendors.

The plan calls for relationship-based access control (OpenFGA, after
Google's Zanzibar) over the hierarchy
`organization → business_unit → vendor_relationship → assessment`. Today
only the organization level exists in the data. There are no
business-unit, vendor-relationship or approval tables, and no approve
endpoint (item 9 adds those).

## Decision

### Every route declares one permission

```python
@router.post("/evaluate", dependencies=[require("can_run")])
```

`require()` (`app/authz/__init__.py`) asks OpenFGA whether
`user:<sub>` has the permission on `organization:<org_id>`, the caller's
org from the token. There are three outcomes:

- allowed: the route runs;
- refused: **403**, before the route runs;
- OpenFGA can't answer (unreachable, timeout, an error): **503**. It never
  fails open.

403, not 404, because the caller is in the right org and lacks a role,
which tells them nothing they don't know. Another org's record is still a
404 (ADR 0009), and row-level security still hides it.

| Routes | Permission | Roles |
|---|---|---|
| `GET` evaluations, jobs, reports, engagements, company search, RAG stats, `/` | `can_view` | viewer, auditor, approver, analyst, risk_manager, org_admin |
| `POST /evaluate`, `POST /engagements`, `POST /engagements/{id}/invite` | `can_run` | analyst, org_admin |
| `/health`, the vendor portal | none | public; the portal's invite token is its own credential (ADR 0005) |

`vendor_contact` gets no client route. In the model it is a relation on
one `vendor_relationship` (`can_answer_questionnaire`), never on the org.

The model also defines `can_approve` (approver, org_admin),
`can_manage_policy` (risk_manager, org_admin), `can_manage_members`
(org_admin) and `can_export_audit` (auditor, org_admin). No route uses
them yet: they are for items 9 and 11 and the policy screens.

### Roles come from the token, per check

Keycloak already assigns the org-level roles and puts them in the access
token (ADR 0006). Each check sends the caller's roles to OpenFGA as
**contextual tuples**, e.g. `user:<sub> analyst organization:<org>`, which
apply to that one check and are never stored. Only the six roles that are
organization relations are sent; `vendor_contact` and Keycloak's default
roles are dropped.

- Nothing to sync, and one place assigns roles.
- A role removed in Keycloak stops working when the 5-minute access token
  expires.
- A token's roles only ever apply in the token's own org, so they can't
  grant anything in another.

Rejected: storing role tuples in OpenFGA. That needs a sync or an admin
API, and two systems could disagree about a user's role.

### OpenFGA stores the model and, later, the relationships

Stored tuples are for what the token can't say: which business unit an
assessment belongs to, roles held in one business unit, who the vendor
contact is. None of those objects exist yet, so for now OpenFGA stores
only the model, and every check is against the organization.

The model (`app/authz/model.fga`) already has the full hierarchy, so
permissions flow down: an org analyst can run anything under the org; a
business-unit analyst can run only in that unit and below; a vendor
contact sees only its own questionnaire. `model.fga.yaml` has 72 checks
that cover this, run by `make fga-test` with OpenFGA's CLI.

When those objects arrive, `require()` gains an object argument (e.g.
`require("can_approve", assessment)`), and their tuples are written when
the rows are.

### Setup and the model

- `model.fga` is the source. `make fga-model` generates `model.json`,
  which the API loads. CI fails if they disagree (`make fga-model-check`).
- At startup the API finds the store by name (`OPENFGA_STORE_NAME`), or
  creates it. If the latest model differs from `model.json`, it writes a
  new one; otherwise it reuses the latest. Every check names that model
  id.
- The comparison ignores the fields OpenFGA fills in (`null`, `""`, `[]`,
  `{}`), but keeps `"this": {}`, which means "assigned directly".
- If OpenFGA forgets the store or model (the in-memory server restarted;
  it answers `400 authorization_model_not_found`), the next check sets up
  again once, then fails closed.
- If OpenFGA is down at startup, the API still starts. Every permission
  check then answers 503 until OpenFGA is back.

### Running it

- Compose: `openfga/openfga:v1.23.1`, in-memory datastore, preshared-key
  auth (`LOCAL_OPENFGA_KEY`, default `vendoriq-fga-local`), playground off,
  HTTP API on `127.0.0.1:8082`. The backend waits for it to be healthy.
- The client is plain HTTP over `httpx`, already installed through groq
  and chromadb, now declared directly. The OpenFGA Python SDK would add
  `aiohttp` for four endpoints.
- Each check takes one round trip to OpenFGA, with a 2-second timeout
  (`OPENFGA_TIMEOUT_SECONDS`).

## Consequences

- **The datastore must move to Postgres before stored tuples exist.** In
  memory, a restart loses everything but the model, which the API writes
  again. That is fine while nothing else is stored, and wrong as soon as
  business units are.
- **Deploying needs an OpenFGA**, reachable at `OPENFGA_API_URL`, with its
  preshared key in `OPENFGA_API_TOKEN`. Without one, every route except
  `/health` and the portal answers 503.
- **Users need roles.** A signed-in user with no VendorIQ role now gets 403
  everywhere. The dev users (ADR 0006) all have one.
- **A new route needs a permission.** `tests/test_authz.py` lists every
  route's permission and fails on a route that has none or the wrong one.
- **A latency cost:** one OpenFGA round trip per request. Caching can come
  later if it shows up in traces.

## Verification

- `make fga-test`: the model's own tests (5 groups, 72 checks), covering
  the role matrix, no role in another org, permissions reaching down the
  hierarchy, business-unit roles holding in that unit and below only, and
  a vendor contact seeing nothing but its questionnaire.
- `tests/test_authz.py` (28 tests; the real-server ones need
  `TEST_OPENFGA_URL`, i.e. `make test-openfga` and CI):
  - every route's permission equals the table above;
  - the role matrix, offline from `model.json` and against a real OpenFGA;
  - no role, or Keycloak's defaults only, gets nothing;
  - roles never hold in another org;
  - only org roles become tuples;
  - over HTTP: 403 before the route runs, 503 when OpenFGA is down, 401
    before any check;
  - the client: setup reused when nothing changed; a changed model
    written; a forgotten store set up again once, then 503; a server
    error, no server or a wrong key all fail closed.
- Offline tests use `tests/authz_fake.py`, which reads the organization
  type from the real `model.json`. The real-server runs of the same matrix
  keep it honest.
- Mutation check: each of these fails at least one test:
  - failing open when OpenFGA is down;
  - ignoring a denial;
  - sending `vendor_contact` as an org role;
  - the comparison dropping `"this"`;
  - a route without a permission;
  - `/evaluate` needing only `can_view`;
  - the model letting viewers run.
