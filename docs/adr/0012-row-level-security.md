# ADR 0012: Row-level security

- **Status:** accepted
- **Date:** 2026-12-14
- **Phase:** 1, item 4

## Context

After item 3 (ADR 0011), every tenant query goes through a repository that
adds the org filter, and every transaction tells Postgres its org with
`set_config('app.org_id', <org>, true)`. Nothing in the database used that
setting. A bug in a repository, raw SQL added later, or SQL injection would
still reach every org's rows. The app also connected as the tables' owner
(on Supabase, `postgres`), which Postgres exempts from row-level security.

## Decision

### Postgres refuses other orgs' rows

Migration 0005 turns on `ENABLE` and `FORCE ROW LEVEL SECURITY` on every
table with `org_id` (`evaluations`, `jobs`, `vendor_engagements`,
`vendor_documents`, `questionnaire_answers`). Each table gets one policy:

```sql
CREATE POLICY tenant_isolation ON <table> TO vendoriq_app
  USING      (org_id = NULLIF(current_setting('app.org_id', true), '')::uuid)
  WITH CHECK (org_id = NULLIF(current_setting('app.org_id', true), '')::uuid);
```

- **No org set: nothing matches.** Reads return no rows; inserts and
  updates are refused.
- **`NULLIF` is required.** After a `SET LOCAL` ends, `current_setting`
  reads back `''` on that connection, not NULL, and `''::uuid` is an
  error. Without `NULLIF`, every query from a task with no org would fail
  on a reused pooled connection instead of seeing nothing. The plan's
  example SQL leaves it out. A test covers it.
- **`WITH CHECK`** stops a row being written for, or moved to, another org.
- **`TO vendoriq_app`.** The policy applies only to the app's role. Every
  other role that isn't exempt sees no rows, including Supabase's `anon`
  and `authenticated` roles behind its auto-generated REST API.
- `cert_cache` stays shared public data (ADR 0010), without RLS.

### Two roles; the app owns nothing

| Role | Login | Can do |
|---|---|---|
| owner (`vendoriq` locally, `postgres` on Supabase) | `MIGRATION_DATABASE_URL` | run migrations |
| `vendoriq_app` | `DATABASE_URL` | SELECT/INSERT/UPDATE/DELETE on the app tables, under RLS |
| `vendoriq_system` | none | owns the three cross-org functions below |

The migration creates both new roles `NOLOGIN`, because a password doesn't
belong in a migration. `scripts/app_db_login.py` (`make db-app-login`; the
Docker image runs it after `alembic upgrade head`) connects as the owner
and gives `vendoriq_app` a login, with the password from `DATABASE_URL`.
Postgres quotes it itself (`format('%L')`), and the password never appears
in an error message.

Roles belong to the whole server, not one database. The migration creates
them only if they are missing, and the downgrade leaves them in place.

### The startup check

`FORCE` holds the owner to the policies too, but superusers and `BYPASSRLS`
roles skip them, and an owner can turn RLS off. Before serving, the API
(`app/db/rls.py`, called from `main_api.lifespan`) refuses to start if its
role:

- is a superuser;
- has `BYPASSRLS`;
- owns a tenant table;
- is a member of `vendoriq_system`;

or if a tenant table is missing or has RLS turned off. A configuration
mistake, such as `DATABASE_URL` still pointing at the owner, stops startup
with a message that lists each problem. It never runs without isolation
unnoticed.

### The two cross-org paths: SECURITY DEFINER functions

ADR 0011 named the only two places that legitimately cross orgs. Under
RLS, `vendoriq_app` can't do either directly. Each now goes through a
narrow function owned by `vendoriq_system`:

| Function | Used by | Can see |
|---|---|---|
| `vendoriq_engagement_for_invite(hash)` | the vendor portal (`find_engagement_by_invite`) | the one engagement with that invite hash |
| `vendoriq_unfinished_documents()` | startup recovery | id, org_id, status of pending/parsing documents |
| `vendoriq_fail_interrupted(ids, error)` | startup recovery | marks `parsing` documents `failed`, nothing else |

`vendoriq_system` has its own policies, limited to what these functions
need: SELECT on engagements, SELECT on documents, and an UPDATE on
documents whose `USING` and `WITH CHECK` allow only `parsing` → `failed`.
The functions pin `search_path`. EXECUTE is revoked from PUBLIC and
granted only to `vendoriq_app`. `vendoriq_app` is not a member of
`vendoriq_system`, so it can't `SET ROLE` to it (tested).

Alternative considered: a second policy that matches on a
`app.invite_token_hash` setting. It needs no extra role, but any SQL the
app runs could set that value, and recovery would still need a broader
read. The functions keep each cross-org read to one fixed query.

On SQLite (tests) the repositories keep their plain queries. The functions
and RLS exist only on Postgres.

## Consequences

- **Deploying to Supabase needs a one-off setup** (it is at 0004 today):
  1. set `MIGRATION_DATABASE_URL` to the current `postgres` URL;
  2. set `DATABASE_URL` to the same pooler host with user
     `vendoriq_app.<project-ref>` and a new password;
  3. run `make migrate` then `make db-app-login`.

  Until then, the API refuses to start against Supabase as `postgres`.
- **Compose** now runs the API as `vendoriq_app` (password
  `LOCAL_APP_DB_PASSWORD`, default `vendoriq-app-local`) and migrations as
  `vendoriq`.
- **Every new tenant table** needs RLS in its own migration. A test fails if
  a model has `org_id` and 0005's table list doesn't. A later migration
  should replace that list with its own. The startup check covers every
  table with `org_id` in the models, so a table that is missed refuses
  startup.
- **Postgres API tests now run as `vendoriq_app`** on a migrated database,
  so the whole API is exercised under RLS. Their own setup and inspection
  run as the owner.
- **Tests can't use `create_all` for Postgres RLS**: policies and functions
  exist only in the migration. The `rls_urls` fixture migrates a
  throwaway database.
- **Pool model.** This is the pooled tenancy model: one schema, every org
  in every table, isolated by RLS. The plan's "Done when" asks for an ADR
  on when to offer a dedicated (silo) database to enterprise clients. That
  belongs with item 13's isolation matrix and is not decided here.

## Verification

`tests/test_rls.py` (Postgres; `make test-postgres` and CI), as
`vendoriq_app` on a database migrated to head:

- with no org, every tenant table looks empty, including on a connection
  where an earlier transaction had set one (the `''` case);
- with an org, `SELECT` with no `WHERE` returns only that org's rows;
- inserting for another org or with no org is refused; moving a row to
  another org is refused; updates and deletes aimed at another org's rows
  change nothing;
- `cert_cache` needs no org;
- every table with `org_id` is enabled, forced and has the policy, and the
  migration's list matches the models;
- the app role isn't a superuser, can't bypass RLS and can't `SET ROLE
  vendoriq_system`;
- the invite function opens an engagement in any org, after which the
  normal tenant queries see it; a plain query can't find it;
- recovery sees every org's unfinished documents and fails only the
  interrupted ones;
- startup accepts `vendoriq_app` and refuses the owner, a table with RLS
  off, an unmigrated database (SQLite is not checked);
- the login grant takes a password with quotes, `$$`, `:` and `%`; refuses
  any role but `vendoriq_app`; reads Supabase's `vendoriq_app.<ref>` user;
- downgrade to 0004 turns it all off, and upgrading again works with the
  roles already present.

`tests/test_tenant.py`, `tests/test_api.py` and `tests/test_engagements.py`
now run their Postgres cases as `vendoriq_app` under RLS.

Mutation check: each of these fails at least one test:

- dropping `NULLIF`;
- a policy of `USING (true) WITH CHECK (true)`;
- leaving out `FORCE`.

End to end on a scratch database: `alembic upgrade head` as the owner,
`app_db_login`, then the API serves `/health` as `vendoriq_app`, and as the
owner refuses to start, listing each reason.
