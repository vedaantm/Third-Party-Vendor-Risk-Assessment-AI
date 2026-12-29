# ADR 0036: Retrieval traces for eval runs

- **Status:** accepted
- **Date:** 2026-12-29
- **Phase:** 2b, item 1 (capture retrieval in eval runs)
- **Builds on:** ADR 0010 (tenant-scoped RAG), ADR 0022 (record and
  replay)

## Context

Phase 2b measures whether the RAG context helps or hurts. That needs to
know, for every agent call, which chunks were retrieved and how near they
were to the query. Today nothing records it:

- **A replay never retrieves.** `ReplaySource.rag_context` returns the text
  the snapshot recorded, which is right: the agents' cached answers
  (ADR 0026) depend on that exact text. But the text alone does not say
  which chunks it came from, what else ranked close, or by how much.
- **The harness must not import `rag_service`.** Importing it opens and
  seeds the production store (`backend/chroma_db`). A test
  (`test_check_and_replay_never_open_the_rag_store`) enforces this.
- **The seed texts and the retrieval code lived inside `rag_service`**, so
  any other store would have needed a copy of them. A copy could drift
  from production and measure something production does not do.

## Decision

1. **The knowledge base becomes a module with no side effects.**
   `app/services/knowledge_base.py` holds the seed texts, `seed()`,
   `require_org()` and `retrieve()`. `retrieve()` takes a set of
   collections and returns the context block plus a trace of every query:
   collection, query text, filter, ranked chunk ids with distances, the ids
   whose text reached the prompt, and a note or error. `rag_service` keeps
   the production store and its public functions; `retrieve_context` now
   returns `retrieve(...).context`. The block is byte-for-byte what it was:
   all 465 recorded contexts (93 cases × 5 agents) are reproduced exactly.
   The unused `n_results` argument of `retrieve_context` is removed.

2. **The eval uses a throwaway store with the production texts.**
   `tests/eval/retrieval.py` opens a Chroma folder in a temporary
   directory, seeds it with `knowledge_base.seed`, and deletes it
   afterwards. It holds no past evaluations, like the eval organisation's
   share of the production store: none of the 93 snapshots has a "PAST
   EVALUATIONS" block. The real `backend/chroma_db` is never opened; a test
   runs the command in a fresh process and checks `rag_service` was not
   imported.

3. **A replay still gives the agents the recorded context.**
   `TracingSource` wraps `ReplaySource`. For each `rag_context` call it
   returns the recorded text unchanged, and also runs the production
   `retrieve()` on the eval store. The trace keeps the recorded text as
   `context` and sets `reproduced` to whether today's retrieval gives the
   same text. When it does not, `retrieved_context` holds today's text and
   the ranking describes today's retrieval, not what the agents saw.

4. **A stale snapshot fails a test.** `test_every_committed_snapshot_
   reproduces_its_recorded_context` runs the trace over every committed
   snapshot. If a seed text or the retrieval code changes what an agent
   would get, the test fails: every eval would otherwise keep measuring
   the old retrieval without saying so. Changing one character of a seed
   text makes it fail (checked).

5. **The trace ranks every chunk, but only the nearest reaches the
   prompt.** For the shared collections (5 benchmarks, 3 compliance texts)
   the eval asks for all of them, so later items can compute hit@k and MRR.
   Production asks for one. The block does not depend on how many are
   ranked (tested).

6. **Same numbers on every run.** Distances are rounded to 4 digits, which
   absorbs float differences between CPUs. The output file has no
   timestamp. Two runs on the same machine give byte-identical files.

7. **Where it goes.** `make eval-retrieval` (or `harness.py retrieval`)
   writes one file, `tests/eval/runs/<UTC time>/retrieval.json`: a
   summary, then every case's traces. It needs no model and no key. With
   `--all` it covers every recorded case and lists the ones with no
   snapshot. It exits 1 when a context is not reproduced or a query
   failed. `harness.py replay --retrieval` adds the same traces to each
   run file, so the agents' answers and their context are in one place.
   Nothing is written to a database.

## Consequences

- The first capture already shows weak retrieval, for later items to
  measure and fix:
  - The Healthcare benchmark never reaches any prompt. The 8 cases whose
    industry is "Healthcare" (40 agent calls) get the Manufacturing
    benchmark 32 times and the IT one 8 times.
  - Only one compliance text reaches a prompt. In 45 of 93 calls it is the
    universal one (the OFAC rule; GDPR and CCPA are not certifications), in
    the rest the industry one, so each agent sees only half the rules.
  - For software vendors ("Software", "Software - Infrastructure") the
    operational and strategic agents get the Manufacturing benchmark in 16
    of 40 calls each. The query text includes the agent's domain, which
    pulls it away from the industry.
- Editing a seed text now means recording again every case whose context
  changes, since their cached agent answers depend on it. A later item may
  add a way to refresh only the `rag_context` calls of a snapshot without
  running the live collectors again.
- The local MiniLM embedding model (about 80 MB) is downloaded once on
  first use, as the backend tests already do.

## Alternatives considered

- **Record the traces at recording time, into the snapshots.** That only
  covers new recordings, re-runs the live collectors (which changes each
  case's fixed input), and would still need the reproduction check.
- **Point `rag_service`'s collections at a temporary folder in the eval.**
  Importing `rag_service` opens and seeds `backend/chroma_db` first.
- **Copy the seed texts into the eval.** A copy can drift from production.
  One module used by both cannot.
