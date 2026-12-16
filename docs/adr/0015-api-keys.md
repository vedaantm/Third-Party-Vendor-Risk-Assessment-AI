# ADR 0015: API keys for integrations

- **Status:** accepted
- **Date:** 2026-12-16
- **Phase:** 1, item 10

## Context

Every caller so far is a person signed in through Keycloak. Integrations,
such as a procurement system starting evaluations or a BI tool reading
results, need a credential that doesn't belong to a person, doesn't expire
every 5 minutes, and can be withdrawn on its own.

The plan asks for keys that are stored as a hash, scoped to one org and a
set of permissions, revocable, with the last use recorded.

## Decision

### The key

`viq_<8 hex>_<43 characters>`: a fixed prefix, a public label, and 32
random bytes. The `viq_` prefix lets the API tell a key from a Keycloak
JWT, and lets secret scanners spot a leaked one.

Only `sha256(key)` is stored, plus its first 12 characters (`prefix`), so
a list of keys can tell them apart. A fast hash is enough: unlike a
password, the key is random and long, so there is nothing to guess.
Hashing it slowly would only slow down every request. The key appears
once, in the response that creates it.

### What a key may do

A key gets `can_view`, `can_run` or both, and never anything else:

- **not `can_approve`.** A decision needs a person who signed in within
  the last 5 minutes (ADR 0014). A key has no sign-in time, so step-up
  would refuse it anyway.
- **not key management or the audit log.** A leaked key mustn't be able to
  mint more keys or read the record of what it did.

Permissions are checked in OpenFGA like everyone else's. The model gains
`type api_key` and two organization relations, `view_key: [api_key]` and
`run_key: [api_key]`. `can_view` and `can_run` include them. A key's
grants are sent as contextual tuples, `api_key:<id> view_key
organization:<org>`, the way a person's roles are. Because the relations
accept only `api_key` subjects, a person can't hold them, and a key can't
hold a role.

The grants are narrowed twice: when the key is read
(`frozenset(permissions) & {can_view, can_run}`), and again when the
tuples are built. A row edited by hand to say `can_approve` gives
nothing more.

### Signing in with a key

`Authorization: Bearer viq_…`. `get_principal` sees the prefix and looks
the key up by its hash. The principal is:

- `user_id = "api_key:<id>"` (so `run_by` and the audit log name the key);
- the key's org, from its row, never from the request;
- no roles, and `key_grants`.

The lookup happens before the org is known. Row-level security would hide
every key, so on Postgres it goes through `vendoriq_use_api_key(hash)`, a
`SECURITY DEFINER` function owned by `vendoriq_system`, like the invite
lookup (ADR 0012). It matches on the hash alone, skips revoked keys, and
returns only the id, org and permissions. It also sets `last_used_at`,
at most once a minute per key, so a busy integration doesn't turn every
request into a write. The request's transaction then enters the key's org
(`tenant.enter_org`).

A malformed, unknown or revoked key is a 401, the same answer for all
three.

### Managing keys

`GET/POST /api-keys`, `DELETE /api-keys/{id}`, all `can_manage_api_keys`
(org_admin). Creating a key also needs a recent sign-in (step-up): a key
is a credential, and an unattended tab shouldn't be able to mint one.

Revoking sets `revoked_at` and `revoked_by`, and the key stops working on
its next request. The row stays. The app's database role may read, add
and update keys, never delete them.

## Consequences

- A key's grants can't be changed. To change them, create a new key and
  revoke the old one, so the audit log shows both.
- There's no expiry date on keys yet; revoking is manual. An optional
  `expires_at` is a small later addition.
- Keys have no UI yet. Org admins use the API.
- Keys are per org, not per business unit, like roles today (ADR 0013).
