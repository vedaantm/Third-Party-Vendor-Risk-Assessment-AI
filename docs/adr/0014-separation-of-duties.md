# ADR 0014: Separation of duties on evaluation decisions

- **Status:** accepted
- **Date:** 2026-12-15
- **Phase:** 1, item 9

## Context

An evaluation ends with the AI's recommendation (APPROVE, REVIEW or
REJECT), but nothing recorded what a person decided. Item 8 added the
`can_approve` permission (approver, org_admin) without an endpoint that
used it. The plan asks for two rules, enforced in the API and not only
in the UI:

- the user who ran an evaluation can't approve it;
- overriding a REJECT needs two approvers.

Threat T-2 (an unattended, signed-in tab) adds a third: a decision should
need a recent sign-in, not just a live session.

## Decision

### Who ran it is recorded

`jobs.run_by` and `evaluations.run_by` hold the token's `sub` of the user
who called `POST /evaluate`, taken from the verified token and never from
the request body. Rows from before this change have `run_by` NULL; they
can't be decided on (409), since the rule can't be checked. Run them
again.

### Decisions are their own table, and append-only

`decisions`: `org_id`, `evaluation_id`, `decided_by`, `decided_by_name`,
`decision` (`approve` / `reject`), `reason`, the AI recommendation at the
time, `created_at`. Unique on `(evaluation_id, decided_by)`: one decision
per approver.

On Postgres the app role has `SELECT, INSERT` only, so a decision can't
be edited or deleted, even by a bug in the app. RLS keeps each org's
decisions apart like every other tenant table (ADR 0012).

### The rules

In `app/services/decisions.py`, plain functions with no database:

| Situation | Answer |
|---|---|
| `run_by` unknown | 409, run it again |
| The caller ran it | 403 |
| The outcome is already final | 409 |
| The caller already decided | 409 |
| Approving over an AI REJECT without a reason | 422 |

The outcome follows from the decisions: any reject → `rejected`;
approvals reach the required number → `approved`; some, not enough →
`awaiting_second_approval`; none → `pending`. Two approvals are required
only to approve over an AI REJECT, one otherwise. Each of the two needs a
reason. A reject is final at once, whoever makes it.

**Final means final.** A decision isn't withdrawn or changed. To revisit
a vendor, run a new evaluation; the old one keeps its record.

### Two approvers at once

`POST` locks the evaluation row (`SELECT … FOR UPDATE`) before reading
its decisions, so two approvers deciding at the same moment take turns:
the second sees the first's decision. The unique constraint backs this
up for a double submit by one user (409).

### Step-up: a recent sign-in

`POST /evaluations/{id}/decisions` needs the token's `auth_time` (when
the user last entered their password and TOTP) at most
`STEP_UP_MAX_AGE_SECONDS` ago, 300 by default. A token without
`auth_time` counts as too old. Otherwise the API answers as RFC 9470
describes:

```
401
WWW-Authenticate: Bearer error="insufficient_user_authentication",
                  error_description="…", max_age="300"
```

The permission check comes first: a viewer gets 403, not an invitation
to sign in again.

The frontend tells this 401 from an expired token by the header (CORS
exposes `WWW-Authenticate`), keeps the user's choice and reason in
sessionStorage, and signs in again with `prompt=login`, so Keycloak asks
for the password and TOTP even with a live session. Back on the report,
the draft is filled in and the user confirms it with a click. Nothing is
sent on their behalf.

### Endpoints

- `GET /evaluations/{id}/decisions` (`can_view`): the outcome, the
  decisions, and `you: {can_decide, why_not, reason_required}`, a hint
  for the UI. `POST` checks everything again.
- `POST /evaluations/{id}/decisions` (`can_approve`, recent sign-in):
  `{decision, reason}`, 201 with the new state.

Another org's evaluation is a 404 on both.

## Consequences

- An approver who signed in hours ago enters their password and TOTP
  again to decide. That is the point (T-2), and the window is a setting.
- Evaluations from before this change can't be decided on without a
  re-run.
- `auth_time` comes from Keycloak's built-in `basic` client scope, which
  `vendoriq-web` has by default. A realm without it makes every decision
  ask for a sign-in that never satisfies the check; the step-up tests
  cover a missing claim.
- Business units, vendor relationships and per-assessment approvers from
  the item 8 hierarchy are still not modelled; approval is org-wide.
