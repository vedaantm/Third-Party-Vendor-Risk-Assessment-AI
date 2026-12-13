# ADR 0009: Evaluations and jobs belong to one org

- **Status:** accepted
- **Date:** 2026-12-13
- **Phase:** 1, item 5

## Context

After item 2 (ADR 0008) every route needs a verified token, but `/evaluations`
and `/jobs` still returned every org's rows. The `evaluations` and `jobs`
tables had no `org_id`, so any signed-in user of any org could list them or
open any of them by id. The ids made guessing easier than it should be:
`eval-` plus 8 hex digits (32 bits) and `job-` plus 12.

Five routes were affected:

- `GET /evaluations`
- `GET /evaluations/{id}`
- `GET /evaluations/{id}/report`
- `GET /jobs`
- `GET /jobs/{id}`

## Decision

### The data

Migration `0004` adds `org_id uuid NOT NULL` to `evaluations` and `jobs`,
with an index on `(org_id, created_at)` for the per-org lists. This is the
same shape as the onboarding tables (ADR 0005) and what item 4's row-level
security policies will compare against.

Existing rows predate tenancy. The migration adds the column as nullable,
fills it with `DEFAULT_ORG_ID`, then sets `NOT NULL`, in one transaction.
This is the backfill that ADR 0008 kept `DEFAULT_ORG_ID` for.

### Writing

`POST /evaluate` takes the org from the token (`OrgId`, ADR 0008) and writes
it onto the job. It passes the org to the background pipeline, which writes it
onto the evaluation and binds it to every pipeline log line next to `job_id`.
An `org_id` in the request body is ignored (tested).

### Reading

Each of the five routes filters by `org_id = <caller's org>` in the same
query that looks the row up. There is no "load, then check" step that could
be forgotten.

Another org's record is **404**, with the same body as a record that doesn't
exist. The job 404 no longer echoes the id back. A 403, or any difference in
the body, would tell a caller that the id exists in some other org.

### Ids

New job and evaluation ids are random UUIDv4 strings (122 random bits). The
org filter is the real guard; unguessable ids are defence in depth, and they
are what the plan asks for.

The columns stay strings, and the routes accept any string, because rows
created before this change keep their `job-…` and `eval-…` ids. They are
stored in the ChromaDB metadata and may be in bookmarks. Rewriting them would
break both and gain nothing, since those rows are already filtered by org.
Changing the columns to native `uuid` would need that rewrite, so it is left
out.

## What this does not cover

- **ChromaDB past evaluations (item 6).** `store_evaluation` still writes every
  org's results into one collection, and the pipeline retrieves similar past
  evaluations from it without an org filter. One org's results can therefore
  reach another org's agent prompts as RAG context. Item 6 adds `org_id` to
  the metadata and a `where` filter. `GET /rag/stats` returns only collection
  counts. *Update (items 6 and 7):* done; see ADR 0010.
- **The database as a backstop (items 3 and 4).** The filters live in the
  route queries. Item 3 moves them into repository classes, and item 4 adds
  row-level security, so a missing filter returns nothing instead of leaking.
- **Roles.** Every signed-in member of an org sees all of that org's
  evaluations. Per-role and per-business-unit checks are item 8 (OpenFGA).
- **`cert_cache`** stays shared: it holds only certifications discovered from
  public sources, keyed by vendor (item 7).

## Consequences

- **Rows from before this change become invisible.** They belong to
  `DEFAULT_ORG_ID` (`00000000-0000-0000-0000-000000000001`), which no
  Keycloak user carries. To hand them to a real org, run this once per table
  (`evaluations`, `jobs`), as the table owner:

  ```sql
  UPDATE evaluations SET org_id = '<org uuid>'
  WHERE org_id = '00000000-0000-0000-0000-000000000001';
  ```

  The other option is to give that org `DEFAULT_ORG_ID` as its `org_id`
  attribute in Keycloak.
- **Supabase** (stamped at `0001`) needs `make migrate` to reach `0004`.
  Until it runs, the new code fails on the missing column; it does not fall
  back to showing everything.
- **The frontend is unchanged.** It never parsed the id format.
- **`make test-postgres` now also runs `tests/test_api.py`.** The isolation
  tests run against a native `uuid` column, not only SQLite's `CHAR(32)`.

## Verification

- **Cross-tenant tests** (`backend/tests/test_api.py`, SQLite and Postgres):
  - Another org's job, evaluation or report is 404, with a body identical to
    a missing id's.
  - The lists show only the caller's org, even when the other org's row is
    newer.
  - A third org with no rows sees empty lists.
  - A job one org starts is 404 to another.
  - An `org_id` in the request body is ignored.
  - New ids are distinct UUIDv4 values, and legacy ids still resolve.
- **Migration tests** (`backend/tests/test_migrations.py`):
  - `0004` backfills existing rows with `DEFAULT_ORG_ID`, on SQLite and on
    Postgres.
  - New rows without an org are refused.
  - The downgrade restores the `0003` schema and keeps the rows.
  - The offline Postgres SQL runs add column, then backfill, then
    `SET NOT NULL`, in that order.
  - `alembic check` passes.
- **Mutation check:** removing any one of the five filters fails at least one
  test.
