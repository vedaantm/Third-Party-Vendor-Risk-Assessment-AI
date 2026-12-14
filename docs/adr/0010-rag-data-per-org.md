# ADR 0010: How RAG data is split between orgs

- **Status:** accepted
- **Date:** 2026-12-13
- **Phase:** 1, items 6 and 7

## Context

Each agent's prompt gets context from three Chroma collections
(`backend/app/services/rag_service.py`). One of them, `vendor_evaluations`,
holds a summary of every finished evaluation: vendor, recommendation, scores,
red flags and the first 400 characters of the explanation. It had no
`org_id`. Retrieval ran across all of it, so one org's vendor names, scores
and conclusions could be retrieved into another org's agent prompts as
"benchmarks", and from there into that org's report.

ADR 0009 scoped the SQL tables. This ADR scopes the vector store, and
records which stores are shared and why.

## Decision

### Which data is shared and which is tenant-owned

| Store | Holds | Owner |
|---|---|---|
| `industry_benchmarks` (Chroma) | seeded text: public industry guidance | shared |
| `compliance_requirements` (Chroma) | seeded text: public compliance guidance | shared |
| `cert_cache` (SQL) and its Redis copy | certifications discovered from public sources, keyed by vendor | shared |
| `vendor_evaluations` (Chroma) | summaries of an org's own evaluations | **tenant** |
| `evaluations`, `jobs`, `vendor_*`, `questionnaire_answers` (SQL) | everything a client or vendor gives us, and our results | **tenant** (ADR 0005, 0009) |

The rule: a shared store holds only public data, written by code we control
(the seed, or public-source discovery). Nothing a client or vendor gives us
is ever written there: client profiles, uploaded documents, questionnaire
answers, evaluation results.

### Past evaluations

- **Writes.** `store_evaluation(evaluation_id, result, *, org_id)` adds
  `org_id` to the entry's metadata. The pipeline passes the job's org, which
  comes from the token (ADR 0009).
- **Reads.** `retrieve_context(..., *, org_id)` queries with
  `where={"org_id": org}`. It counts only that org's entries to size the
  query, so an org with no history gets no "past evaluations" section, even
  when other orgs have many.
- **`GET /rag/stats`** counts past evaluations for the caller's org only.
  The other two counts are of shared, public data.

### No unfiltered fallback

`org_id` is a required keyword argument. A missing, empty or non-UUID value
raises `MissingOrgError` before any collection is queried or written. The
check sits outside the existing `try` blocks, which log a retrieval failure
and carry on, so it can't be swallowed. In the pipeline the error fails the
job; it never returns context.

The org is stored in canonical UUID form (lowercase, hyphenated), so the
filter matches however the token spelled it.

### Existing entries

Entries written before this change have no `org_id`, so the filter never
returns them. `backend/scripts/tag_past_evaluations.py` tags them with
`DEFAULT_ORG_ID`. It is a dry run unless `--apply` is passed, and it only
touches entries without an `org_id`.

**Tag, not delete.** The Chroma id is the `evaluation_id`, and migration
`0004` already gave each of those rows in the SQL `evaluations` table to
`DEFAULT_ORG_ID`. Tagging keeps the two stores in agreement. The entries stay
hidden from every org, like their SQL rows, until someone reassigns them.
Deleting them would throw away history that ADR 0009 already decided to keep.

The script doesn't import `rag_service`, which opens and seeds the store at
import time. Under pytest it refuses the real `backend/chroma_db` before
opening anything (the path guard moved to `app/services/chroma_paths.py` so
the script can use it).

## What this does not cover

- **The store is still one collection** with a metadata filter, not one
  collection or database per org. The filter is enforced in the only three
  functions that touch the collection. Phase 4 moves RAG to pgvector, where
  row-level security (item 4) enforces it in the database.
- **Cross-org benchmarks.** If they are ever wanted, they should be anonymised
  aggregates that each client opts into, computed into a shared collection,
  never raw entries.
- **`cert_cache` keys** are vendor names, and a client chooses which vendors
  to evaluate. So a cache hit says that *someone* evaluated that vendor
  recently, though not who. That is acceptable for public certification
  data; the cached content itself carries nothing from the client.

## Consequences

- After deploying, run the backfill once against the production store, with
  the API stopped:

  ```bash
  cd backend
  uv run python -m scripts.tag_past_evaluations          # report
  uv run python -m scripts.tag_past_evaluations --apply  # tag
  ```

  Before it runs, untagged entries are simply never retrieved. Nothing leaks
  in the meantime.
- If the pre-tenancy SQL rows are reassigned to a real org (ADR 0009), give
  their Chroma entries the same org; the script only handles untagged ones.

## Verification

All in `backend/tests/test_rag.py`, on a temporary Chroma directory per test.

- **Item 6:**
  - Org A's evaluation is never retrieved for org B. It is retrieved for A
    even when B has 12 entries nearer the query.
  - Every entry is stored with its org, in canonical form.
  - A read without a valid org raises and queries nothing. The org argument
    is required.
  - A write without one raises and stores nothing.
  - The shared benchmarks and compliance text are returned, identically, to
    both orgs.
  - `/rag/stats` is per org.
- **Backfill:**
  - A dry run changes nothing.
  - `--apply` tags only untagged entries and keeps their other metadata.
  - A second run is a no-op.
  - A store with no collection is a no-op.
  - A path with no store (a missing or empty folder) is reported and left
    as it was; no Chroma client is opened and nothing is created.
  - The real directory is refused before a Chroma client is created.
- **Item 7:**
  - The real evaluation pipeline runs with marker strings in the client
    profile, agent outputs and explanation. The markers reach the tenant
    stores, and none reach `cert_cache` (SQL or Redis) or the shared
    collections. The cert cache holds exactly the public discovery result.
  - A real parse of a synthetic SOC 2 report, plus a questionnaire answer,
    writes nothing to any shared store. The document text, the extracted
    auditor and the answer appear in none of them.
  - A static check: only `_seed_benchmarks` writes to the shared collections.
- **Mutation checks:** each of these makes a test fail:
  - dropping the `where` filter;
  - counting all orgs;
  - leaving `org_id` out of the metadata;
  - accepting a missing org;
  - swallowing the org check;
  - writing an evaluation into a shared collection;
  - putting client data into the cert cache.
