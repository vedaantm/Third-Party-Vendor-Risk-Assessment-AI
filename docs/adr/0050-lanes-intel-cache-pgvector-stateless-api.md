# ADR 0050: Priority lanes, a shared intelligence cache, the RAG store in pgvector, and a stateless API

- **Status:** accepted
- **Date:** 2027-01-02
- **Phase:** 4, items 5–8
- **Builds on:** ADR 0049 (workflows, rate limiter), 0010 (tenant RAG data),
  0036–0043 (retrieval evals and the RAG gate), 0005 (vendor documents),
  0012 (row-level security)

## Context

After ADR 0049, evaluations ran as Temporal workflows on workers. Four
things still stopped the system from running as several processes for
many clients:

- One queue: a 5,000-vendor import would sit in front of the one
  evaluation a person was watching, and one org could fill every worker.
- Every evaluation fetched the same public data again (Microsoft's market
  data, OFAC screening, news), once per org.
- The RAG store was a Chroma folder on one machine. The API and the worker
  had to share a Docker volume, and a second machine couldn't read it.
- Uploaded documents were files in the API process's folder, and their
  parse was a background task in that process: a second API process could
  not see them, and a restart lost the parse.

## Decision

**Priority lanes and per-org fairness (item 5).**
- `POST /evaluate` takes `lane`: `interactive` (the default), `bulk` or
  `monitoring`. Each lane is its own Temporal task queue,
  `<TEMPORAL_TASK_QUEUE>-<lane>`, with its own workers:
  - `python -m app.workflows.worker --lane bulk`;
  - the compose services `worker`, `worker-bulk` and `worker-monitoring`.
- Within a lane, an org runs at most `ORG_MAX_RUNNING_EVALUATIONS` (3) at
  once (`app/workflows/lanes.py`). This is a Redis sorted set per
  (org, lane) of job ids, each scored with the time its lease ends.
- `acquire_slot`, the workflow's first step, takes a place. `persist` and
  `mark_failed` give it back. The lease of a worker that died runs out
  after 6 hours.
- A job with no free place does not hold a worker while it waits. The step
  fails at once with `SlotBusy`, and Temporal's retry policy asks again,
  backing off to once a minute for up to 6 hours. So the waiting jobs of
  one org never block the jobs of another.
- Only workflows whose input has a `lane` run `acquire_slot`. A workflow
  started before this change replays its recorded history unchanged.
- The model rate limiter (ADR 0049) keeps `LLM_INTERACTIVE_RESERVE` (30%)
  of each provider bucket for interactive evaluations. A bulk or
  monitoring request goes only if that much would still be left after it.
  The org's own bucket keeps no reserve.
- Redis down means no cap, never a stopped evaluation.

**Shared intelligence cache (item 6).**
`app/services/intel_cache.py` keeps public facts in Redis, shared by
every org:
- Financials are keyed by `VendorIdentity.cache_key` and kept for 24 h.
- Sanctions, legal news and recent news are keyed by name plus industry
  (the industry is part of the scraper's answer) and kept for 1 h, so a
  new designation reaches the next evaluation quickly.

Both TTLs are settings. Only public data goes in: nothing there depends on
the org asking. A result that shows a collector failed is never cached:
OFAC `unavailable`, or financials where every collector came back empty,
which a rate-limited Yahoo also looks like. Recording an eval snapshot
never uses the cache: a snapshot is of the world as it is now.

**The RAG store in Postgres with pgvector (item 7).**
- Migration 0012 adds two tables:
  - `knowledge_chunks` holds the shared texts. It has no org, the app may
    only read it, and `scripts/seed_knowledge.py` writes it as the owner.
  - `evaluation_embeddings` holds past evaluations. It has `org_id NOT
    NULL` and the same row-level security policy as every tenant table.
    The app may read, add and update it, never delete.
- Both tables have `embedding vector(384)` and an HNSW index with
  `vector_cosine_ops`.
- `app/db/vectors.py` queries with `embedding <=> q`, with
  `hnsw.iterative_scan = strict_order`, so filtering by org never cuts a
  result short. On pgvector older than 0.8 that setting doesn't exist, so
  it falls back to an exact scan, not a short result.
- Reads of past evaluations always run inside the org they filter on, and
  a read without an org filter is refused.
- The embeddings come from `app/services/embeddings.py`, a copy of
  Chroma's `ONNXMiniLM_L6_V2`: the same published model archive, checked
  by SHA-256 in the same cache folder, and the same tokenising, pooling
  and normalising. Its vectors were bit-identical to Chroma's on 56 texts.
  `tests/fixtures/minilm_reference.json` keeps Chroma's output for the
  test.
- The Docker image downloads the model at build time, so a container never
  fetches it.
- `knowledge_base.retrieve` is unchanged except that it is async. The eval
  store is `MemoryCollection`, exact cosine ranking in memory with the same
  texts and embeddings, replacing the throwaway Chroma folder.
- `scripts/backfill_evaluation_embeddings.py` rebuilds every past
  evaluation's entry from the `evaluations` table, each org inside its own
  scope. It writes only missing entries, and the container runs it at
  start. The Chroma-only script `tag_past_evaluations.py` is gone.
- chromadb is removed. So are the eight pip-audit exceptions it needed
  (four Chroma advisories, and four for orjson, which only Chroma
  installed). `make audit` is clean with none.

**A stateless API (item 8).**
- Uploaded documents go to an S3-compatible bucket
  (`app/services/storage.py`, `DOCUMENT_STORAGE=s3`) that every API
  process and worker reads. `local` keeps the folder, for one process and
  for tests.
  - Compose runs SeaweedFS's S3 gateway (`objects`, Apache 2.0), because
    MinIO no longer publishes images. Any S3 service works through
    `S3_ENDPOINT_URL`.
  - The bucket needs its key; anonymous reads are refused (tested).
  - `make documents-to-s3` copies documents stored on disk before this
    change into the bucket.
- With `WORKFLOW_ENGINE=temporal`, a document is parsed by
  `ParseDocumentWorkflow` on an interactive worker, not in the API
  process. Its id is the document's, so it is never queued twice.
  - A worker that dies mid-parse is retried by Temporal. After the last
    attempt, the document is marked interrupted, and the vendor retries by
    uploading it again.
  - If Temporal can't be reached at upload, the document stays `pending`.
    The next API or worker start queues it.
  - The inline engine keeps the in-process task and its startup recovery.
- `GET /healthz` is 200 while the process runs.
- `GET /readyz` is 200 when these answer:
  - the database;
  - Temporal, under the temporal engine;
  - the bucket, with s3 storage.

  It is 503 from the moment SIGTERM arrives, while uvicorn finishes the
  open requests (`--timeout-graceful-shutdown 30`).
- Redis is reported but never makes the process unready: every use of it
  degrades without it, and taking every API process out of rotation
  because a cache is down would turn a slower service into no service.

## Measured

- **Retrieval (`make eval-rag-gate` against main):**
  - benchmarks: context recall 0.63 → 0.63, MRR 0.76 → 0.76;
  - compliance: context recall 0.61 → 0.61, MRR 0.90 → 0.90;
  - 465 of 465 recorded agent contexts reproduce, and there are 0
    cross-tenant results.
- **Smoke set (`make eval`, from the cache):** identical to main.
  Accuracy 55%, false APPROVE 0%, ECE 0.36, grounding failures 3.0%.
- **pgvector against the exact in-memory store, on Postgres (test):** the
  same ranking of every shared chunk, with distances within 0.001.
- **The built image, against a fresh pgvector Postgres and SeaweedFS:**
  - migrations ran as the owner (extension included), the seed wrote 8
    chunks, and the API started as the app role under row-level security;
  - `/readyz` returned 200, with storage ok and Redis down;
  - retrieval returned the org's own past evaluation and not another
    org's;
  - the backfill added an old evaluation, then nothing on a second run.

## Consequences

- The RAG store, documents and job state no longer live in any process,
  so API processes and workers can be added or removed freely (item 12
  proves it behind a proxy).
- Past evaluations are in the database with the rest of the org's data:
  they are covered by its backups and by row-level security.
- A bulk import now waits its turn instead of delaying interactive work.
  The cap is per lane, so an org's bulk work never holds up its own
  interactive evaluations.
- Intel cache TTLs trade freshness for cost. Sanctions and news are kept
  short on purpose.
- Supabase needs the `vector` extension (available there). Migration 0012
  creates it as the owner.
