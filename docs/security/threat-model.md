# Threat notes: tenant isolation

What one client company (a tenant) could learn about another, what stops
it, and what is left. Add a row whenever a design choice leaves a known,
accepted risk. Remove it when the risk is closed.

## What stops direct access

A tenant can't read, change or confirm the existence of another tenant's
records:

| Layer | Control | Record |
|---|---|---|
| Sign-in | Keycloak access tokens; `org_id` comes only from the token, and only an admin can set it | ADR 0006, ADR 0008 |
| App | Every query goes through a repository that adds the org filter; another org's record is a 404 | ADR 0009, ADR 0011 |
| Database | Postgres row-level security on every tenant table; the app's role can't bypass it | ADR 0012 |
| RAG | Past evaluations are stored and queried per org | ADR 0010 |

## Accepted risks (shared data)

Some data is shared on purpose: public facts that every tenant would fetch
anyway, kept once to save time and cost. None of it holds a tenant's
private data (ADR 0010). What it can still give away is that *someone*
looked.

| ID | Risk | Who learns what | Severity | Status | Ways to close it |
|---|---|---|---|---|---|
| T-1 | Shared certification cache reveals recent interest in a vendor | See below | Low | Accepted, 2026-12-15 | See below |

### T-1: the certification cache shows that someone looked

**What is shared.** Certification discovery results (EDGAR, FedRAMP, CSA
STAR) are cached per vendor name in Redis and in the `cert_cache` table
for 7 days, and every tenant reads the same entry
(`app/api/routes.py`, `_read_cert_cache`).

**What leaks.** No tenant sees who looked a vendor up, when, or what they
concluded. But a tenant evaluating a vendor can tell whether the cache
had it:

- **Job steps.** On a miss, the job reports the step "Discovering
  certifications: EDGAR → FedRAMP → CSA STAR" (`GET /api/v1/jobs/{id}`,
  shown as the progress text in the frontend). On a hit that step never
  appears.
- **Timing.** A hit skips the web lookups, so the evaluation finishes
  sooner.

So a hit means: another tenant (or this one) evaluated the vendor in the
last 7 days and got meaningful results. Results with nothing meaningful
(e.g. only `CSA_STAR`) aren't cached, so a miss proves nothing.

**Severity: low.** It reveals interest, never identity or results. For
widely used vendors (Okta, Microsoft) it says nothing anyone wouldn't
assume. It matters for a small or unusual vendor, where "someone else on
this platform is assessing them" could be a meaningful signal, e.g. to a
competitor of the client.

**Ways to close it,** cheapest first:

1. Report the same steps on a hit and a miss, so job progress reveals
   nothing. Timing still does.
2. Pad cached runs to the time an uncached run takes. This removes the
   speed benefit for the user, though not the cost saving.
3. Pre-fill the cache with common vendors and refresh it on a schedule,
   so a hit no longer implies another tenant's request.
4. Let a tenant opt out of the shared cache. It then always fetches
   fresh: slower and dearer, but nothing is shared.

**Review before** Phase 4 item 6 (the shared intelligence cache). It
deliberately makes more data shared this way, so this trade-off should be
decided there, not later.
