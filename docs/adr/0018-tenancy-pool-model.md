# ADR 0018: Tenancy: one shared database (pool), and when to offer a silo

- **Status:** accepted
- **Date:** 2026-12-16
- **Phase:** 1, item 13 (the phase's "done when")

## Context

Phase 1 made VendorIQ multi-tenant. There are three common ways to keep
customers' data apart:

| Model | What it means | Isolation | Cost and effort |
|---|---|---|---|
| **Pool** | All orgs in the same tables, each row tagged `org_id` | Enforced by the app and the database (RLS) | Lowest: one database to run, migrate and back up |
| **Bridge** | One database, a schema per org | Stronger: separate tables | A migration runs once per org; connection pools per schema |
| **Silo** | A database (or whole stack) per org | Strongest: separate servers | Highest: N databases to run, patch, migrate and monitor |

## Decision

**Pool**, for every org by default. What holds it together, from Phase 1:

1. **The token decides the org**, never the request (ADR 0008, 0009).
2. **Every query is scoped**: repositories add `org_id` (ADR 0011).
3. **The database enforces it too**: row-level security, forced, on every
   tenant table. The app runs as a role that can't bypass it (ADR 0012).
   A query with no org set sees nothing.
4. **Permissions** per org in OpenFGA (ADR 0013), including API keys
   (ADR 0015).
5. **Shared data is public-only**: the certification cache and public
   signals hold nothing a customer uploaded (ADR 0010).
6. **Proved in CI**, on Postgres as the app role:
   - every route with an id answers 404 for another org's resource;
   - no list shows another org's rows (`tests/test_isolation.py`);
   - every route needs a token (`tests/test_auth.py`);
   - with no org set, every tenant table is empty (`tests/test_rls.py`).

Why pool: VendorIQ is pre-revenue with a handful of orgs. One database
keeps cost on the free road (Phase 7), and a migration is one run. The
defence in depth above gives two independent barriers, the app's filters
and RLS, each tested, so a bug in one doesn't leak data.

## When to offer a silo

A dedicated database (same code, its own `DATABASE_URL`, its own Keycloak
realm or org) for an enterprise client when **any** of these holds:

- **contract or regulation** requires physical separation, or data in a
  specific region (data residency), e.g. banks, healthcare, government
  (FedRAMP-like buyers);
- **their own encryption keys** (BYOK/HYOK) on their data at rest;
- **noisy neighbour**: their volume would affect everyone else's latency
  beyond what per-org limits (ADR 0017) can smooth;
- **a separate maintenance window** or backup and restore on their own
  schedule (restoring one org from a shared backup is hard);
- **they pay for it**: a silo costs a database, monitoring and a
  migration run, and is priced as an enterprise tier.

The code needs no fork for a silo: the same image, pointed at another
database, with the same RLS. Supporting it means deployment tooling (a
deployment per silo in Terraform, Phase 7) and migrations run across
every database. Bridge (schema per org) isn't planned. It costs most of
a silo's operational work without a silo's guarantees.

## Consequences

- Isolation rests on Postgres RLS being correct. The tests prove our
  policies, not Postgres itself; a Postgres bug would be shared by every
  org. That's accepted for the pool tier, and is one reason a silo
  exists.
- The shared certification cache is a known, accepted side channel (T-1).
- Moving an org from pool to silo is a data export by `org_id` (every
  tenant table has it), then a cutover. It's documented here, not built.
