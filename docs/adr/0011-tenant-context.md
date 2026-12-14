# ADR 0011: Tenant context and repositories

- **Status:** accepted
- **Date:** 2026-12-14
- **Phase:** 1, item 3

## Context

After items 5, 6 and 7, every tenant query filtered by org, but each one
did so by hand. Routes took `org_id: OrgId` and wrote
`.where(Model.org_id == org_id)` themselves, in ten places across
`routes.py`, `engagements.py` and the document parser. One forgotten filter
in a new route would leak another org's data, and nothing would catch it
except a cross-tenant test someone remembered to write.

Postgres also had no idea which org a query was for, so row-level security
(item 4) had nothing to check against.

## Decision

### One place holds the org: a context variable

`app/db/tenant.py` holds the org for the request or background task that is
running, in a `ContextVar`. It is set in exactly three places:

| Where | Org comes from |
|---|---|
| `get_principal` (`app/auth.py`) | the verified access token |
| the vendor portal (`_engagement_for_token`) | the engagement the invite token opens |
| `tenant_scope(org_id)` around background work | the org the request handed over: the evaluation pipeline, a document parse |

A background task outlives its request, so it gets the org as an argument
and enters it explicitly; it never relies on inheriting the request's
context. Startup recovery returns `(document_id, org_id)` pairs, and each
requeued parse runs in its own org.

Each asyncio task has its own copy of the variable, so concurrent requests
and pipelines can't see each other's org. On top of that,
`main_api.request_context` clears it as each request starts and ends, as it
already did for the logging context. A test showed why: when the app runs
inside the caller's task (httpx's in-process transport, and potentially some
servers), an org set by one request was otherwise still there for the next.

Only a canonical UUID string is accepted. Anything else raises
`NoTenantError`.

### Only repositories build SQL

`app/db/repositories.py` holds every query the app makes. A tenant
repository takes only a session. It reads the org from the context, adds
the org filter to every read, update and claim, and stamps new rows with the
org, overwriting whatever `org_id` the row was given. If no org is set, it
raises `NoTenantError`: that is a programming error (a 500), never someone
else's data and never a 404.

Three things are deliberately not tenant-scoped, and their names say so:

- `CertCacheRepository`: shared public data (ADR 0010), no `org_id`.
- `find_engagement_by_invite()`: the portal has no sign-in. The invite
  token's hash is unique across orgs, so it names one engagement, whose org
  the request then enters. This is the only cross-org read a request makes.
- `MaintenanceRepository`: startup recovery of unfinished parses, across
  every org. It is never used from a request.

Routes no longer take `org_id` for queries. Auth stays on the whole router
(`main_api.register_routes`). If a route were ever registered without it,
its repository would raise instead of returning every org's rows.

A static test (`tests/test_tenant.py`) fails if any module outside `app/db`
imports a query builder (`select`, `update`, `delete`, `insert`, `text`) from
SQLAlchemy, or calls `execute`, `scalars`, `scalar` or `get` on a session.

### Postgres learns the org on every transaction

A SQLAlchemy `after_begin` hook runs
`SELECT set_config('app.org_id', <org>, true)` at the start of every
transaction a session begins, when an org is set. This is the parameterised
form of `SET LOCAL app.org_id = '<org>'`: the org is sent as a bind
parameter, never pasted into SQL. If the org is first known mid-transaction
(the portal), `tenant.enter_org` applies it to the open transaction too.

It must be `LOCAL` (the `true` argument). A session-level `SET` stays on the
connection after the transaction ends. The next user of that pooled
connection, whether through SQLAlchemy's pool or Supabase's pooler, would
inherit another org's setting. `LOCAL` ends with the transaction.

Nothing reads `app.org_id` yet. Row-level security (item 4) will, as a
second guard behind the repository filter. SQLite has no such setting, so
there the hook does nothing.

## Consequences

- A new tenant query means a new repository method, which carries the
  filter. Forgetting it in a route is no longer possible, because routes
  can't build SQL.
- Background work must be given its org and wrapped in `tenant_scope`. If it
  isn't, it fails loudly with `NoTenantError` on its first query.
- `parse_document` now takes `(document_id, org_id)`.
  `recover_stuck_documents` returns `(id, org_id)` pairs.
- Under row-level security (item 4), the two cross-org paths need care.
  The invite lookup becomes a narrow `SECURITY DEFINER` function, and
  startup recovery runs as a role that can see every org. Both are named
  above so item 4 can find them.
- The OrgId dependency stays for routes that hand the org to background
  work (`POST /evaluate`) or to the vector store (`/rag/stats`).

## Verification

- `tests/test_tenant.py`, on SQLite and on Postgres (`make test-postgres`):
  - scopes nest, are restored after errors, stay apart between concurrent
    tasks, and refuse anything that isn't a UUID string;
  - a request sees its token's org, and the next request on the same task
    sees none; the portal's org doesn't carry over either; an org left in
    the calling context is cleared;
  - every tenant repository refuses to run with no org; reads never return,
    and writes never change, another org's rows; new rows get the context's
    org whatever they were given;
  - on Postgres, every transaction starts with `app.org_id`, and on a
    one-connection pool the setting never carries over to the next
    transaction (with a commit, which a rolled-back test would hide);
  - the static no-SQL-outside-`app/db` check, with a self-test.
- Mutation check: each of these changes fails at least one test:
  - removing the org filter from a read, or from the reparse claim;
  - letting `add` keep a caller's `org_id`;
  - `SET` instead of `SET LOCAL`;
  - removing the `after_begin` hook;
  - removing the middleware clear;
  - running the pipeline or a parse outside its scope;
  - the portal not entering its org, or entering it without telling the
    open transaction.
