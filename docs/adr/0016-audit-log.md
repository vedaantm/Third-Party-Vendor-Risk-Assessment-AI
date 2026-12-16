# ADR 0016: Tamper-evident audit log

- **Status:** accepted
- **Date:** 2026-12-16
- **Phase:** 1, item 11

## Context

Customers' auditors will ask who approved a vendor, who created an
integration key, and whether the record could have been changed. The
application logs (structlog) go to stdout and can be lost or edited. The
plan asks for an append-only `audit_events` table, hash-chained, with a
nightly check.

## Decision

### What is recorded

Each event is written in the **same transaction** as the action it
records, so the two commit together or not at all:

| Action | Actor | Target |
|---|---|---|
| `evaluation.requested` | who ran it (person or key) | job |
| `decision.recorded` | the approver | evaluation (details: decision, reason, outcome) |
| `api_key.created`, `api_key.revoked` | the org admin | API key (name, prefix; never the key) |
| `engagement.created`, `engagement.invite_reissued` | the user | engagement (never the invite token) |
| `document.uploaded` | `vendor:<engagement id>` | document (filename, sha256, size) |

The list lives in `app/services/audit.ACTIONS`; recording anything else
raises an error. A refused action records nothing.

### The chain

One chain per org. Each event has `seq` (1, 2, 3…), `prev_hash` (the
previous event's hash, or 64 zeros for the first) and

```
hash = sha256(prev_hash + payload)
```

`payload` is every other field (org, seq, actor, action, target, details,
time) as JSON with sorted keys, no spaces, and the time in UTC to the
microsecond. The same event always hashes the same, on SQLite or Postgres.

Change any field of an event and its hash no longer matches. Change the
hash too, and the next event's `prev_hash` no longer matches. Remove or
reorder an event and `seq` shows it.

Per-org chains, not one global chain: under row-level security each org
can read and verify its own chain, and nothing about another org.

### Who can change it

The app's database role may `SELECT` and `INSERT` on `audit_events`,
never `UPDATE` or `DELETE` (migration 0008). Tests prove both are
refused, even in the caller's own org. The chain covers the remaining
case: someone with the database owner's password editing rows directly.

### Two events at once

`record()` takes a transaction-scoped advisory lock for the org
(`pg_advisory_xact_lock`), reads the last event, and inserts the next.
Two requests take turns, and the chain never forks. A unique
`(org_id, seq)` constraint backs this up.

### Reading and checking

- `GET /audit-events` (newest first, paged by `before_seq`) and
  `GET /audit-events/verify` (recomputes the whole chain), both
  `can_export_audit`: auditor and org_admin.
- **Nightly:** `scripts/verify_audit_chain.py` checks every org. It
  connects as the app. Only the list of orgs comes through a narrow
  `SECURITY DEFINER` function (`vendoriq_audit_orgs()`, org ids only); each
  chain is then read inside its own org. A broken chain logs
  `audit.chain_broken` at error level and the script exits 1.
  - Locally the `audit-verify` Compose service runs it once a day, and
    `make audit-verify` runs it by hand.
  - In the cloud (Phase 7) it becomes a scheduled task.

## Consequences

- **A deleted tail isn't detectable from the chain alone.** Removing the
  newest events leaves a shorter chain that is still valid. Closing that
  needs an anchor outside the database, e.g. publishing each org's latest
  hash daily (to object storage with object lock, or to the customer).
  Recorded as threat T-3.
- Verifying is linear in the number of events. It's fine at today's sizes;
  checkpoints (verify from the last verified seq) come when it isn't.
- Events are written from the request's session, so the audit write adds
  one lock and one query to each recorded action.
