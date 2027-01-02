# ADR 0051: Live progress, safe retries, database scaling, and API replicas behind a proxy

- **Status:** accepted
- **Date:** 2027-01-02
- **Phase:** 4, items 9–12
- **Builds on:** ADR 0050 (stateless API, object storage), 0049 (workflows),
  0016 (the audit chain), 0012 (row-level security)

## Context

After ADR 0050 any API process could serve any request. Four things were
still missing before running several of them for many clients:

- The job page asked `GET /jobs/{id}` every 3 seconds: a request per
  watcher every 3 s, and progress up to 3 s late.
- A double click, or a client retrying after a dropped connection, started
  a second evaluation of the same vendor: twice the tokens, two jobs.
- The database was the part that had to grow: a fixed pool of 5 + 10 in
  every process, whatever it ran; two tenant tables with no
  `(org_id, created_at)` index; an audit log that only ever grows, in one
  table; every finished job's full result (tens to hundreds of KB) in a
  JSON column, next to the same data per agent in `evaluations`.
- Nothing showed that several API processes work behind one address, and
  each ran the migrations at start with nothing stopping two doing so at
  once.

## Decision

**Live progress: `GET /jobs/{id}/events` (item 9).**
- Server-sent events. Each event is `event: job` with the same JSON as
  `GET /jobs/{id}`; the stream ends once the job is complete or failed.
- Stateless: the handler reads the job (and, for a running workflow, asks
  Temporal) once a second and sends it when it has changed. Each read uses
  a short database session of its own, so an open stream holds no
  connection while it waits. No pub/sub to keep consistent, and any
  process can serve any stream.
- A stream ends, and the client reconnects, after 10 minutes (so a revoked
  token stops being served within that time), when the process starts
  draining, or if the job can no longer be read. A comment every 15 s keeps
  proxies from closing it; `X-Accel-Buffering: no` stops nginx holding
  events back.
- The browser's `EventSource` can't send the `Authorization` header, so
  the frontend reads the stream with `fetch` (`streamJob` in
  `src/api/client.ts`). `useJobEvents` replaces `useJobPolling`: it reopens
  a stream the server ended at once, retries a dropped one after 3 s, and
  stops after 5 failures in a row or a 404.
- Another org's job is 404 before any stream starts.

**Safe retries: `Idempotency-Key` on `POST /evaluate` (item 10).**
- The client sends a key per submission (the frontend: a random one for
  each state of the form, so a double click or a retry sends the same
  key, and any edit a new one).
- The first request with the key runs. For 24 hours a repeat with the
  same key and body gets the first one's 202 response again, with
  `Idempotent-Replayed: true`: the same job, nothing spent.
- In Redis, under `vendoriq:idem:<org>:<sha256(user, key)>`: keys are per
  org and per user, so a key can never return another user's job. A claim
  is taken with `SET NX` and a 120 s lease; only its holder (a random
  token) may complete or free it (Lua compare-and-set).
- A repeat while the first is still being accepted: 409 with
  `Retry-After: 1`. The same key with another body: 422. A malformed key:
  400. A refused request (429, 503, a validation error) frees its key, so
  the client may retry with it.
- Checked before anything else, so a replay costs no capacity.
- Redis down: the request runs unguarded and that is logged. A possible
  duplicate costs tokens; refusing every evaluation while Redis is down
  would stop the product.
- nginx never resends a POST itself (it retries only idempotent methods).

**Database scaling (item 11).**
- *Pool sized to the work.* `DATABASE_POOL_SIZE` (5) and
  `DATABASE_MAX_OVERFLOW` (10) are settings. A worker raises its pool to
  `WORKER_MAX_ACTIVITIES` (10) at start, one connection per step it may run
  at once (`database.use_pool_size`). The budget is in `docs/scaling.md`;
  the compose Postgres allows 200 connections.
- *Indexes.* `(org_id, created_at)` on `audit_events` and
  `evaluation_embeddings`, the two tenant tables without one.
- *`audit_events` partitioned by month* (declarative range partitioning on
  `created_at`, Postgres only): `audit_events_YYYY_MM`, plus
  `audit_events_default` for anything outside them. Migration 0013 copies
  every event in unchanged, so every chain still verifies.
  - A partitioned table can't have a constraint across partitions. So the
    primary key becomes `(id, created_at)` there, and the unique
    `(org_id, seq)` goes, on every database.
  - Its guarantee (no gaps, no forks) moves to a new tenant table,
    `audit_chain_heads`: each org's last `seq` and `hash`. Every append
    moves it from `n` to `n + 1` in the same transaction as the event,
    only if it is still at `n`, so of two appends of one `seq` only one can
    commit. The per-org advisory lock still makes appends take turns.
    With no head (a database from before), an append continues from the
    last event.
  - `vendoriq_audit_partition(month)` makes a month's partition, moving in
    any of its rows the default partition caught. It is owner-only
    (`REVOKE ... FROM PUBLIC`). `scripts/audit_partitions.py` runs it at
    every start, for this month and the next twelve.
  - Row-level security is enforced on the table a query names, so a
    partition read directly would skip it. The app role has no grant on
    any partition, and the startup check (`app/db/rls.py`) now refuses to
    start if it can use one, as well as if a partitioned tenant table lacks
    forced row-level security.
  - The drift check (`alembic check`) leaves the partitions out: they are
    made at run time, not by the models.
- *Large blobs in object storage.* A finished job's result and an
  evaluation's per-agent outputs are written gzipped to the document
  storage (S3-compatible, or the local folder), under
  `blobs/<org>/jobs/<job>/result.json.gz` and
  `blobs/<org>/evaluations/<id>/agent_outputs.json.gz`. The row keeps only
  the key (`jobs.result_key`, `evaluations.agent_outputs_key`).
  - The blob is written before the row names it, so no row points at a
    missing blob; a retried step writes the same key again.
  - Keys are made from the org and the row's id, never from a client, and
    a key is only read after the org-filtered row that names it.
  - Old rows keep their JSON column, and readers fall back to it;
    `make blobs-to-storage` moves them (storage first, then the row,
    `updated_at` unchanged).

**Several API processes behind one address (item 12).**
- An nginx `proxy` service is the API's address (port 8000, as before);
  the `backend` service has no port of its own, so
  `docker compose up --scale backend=3` works (`make scale-up`, with
  `WORKER_REPLICAS` interactive workers).
- nginx (1.29.8, pinned by digest) asks Docker's DNS again every 5 s
  (`server backend:8000 resolve`), so replicas added, removed or restarted
  are picked up without a restart. A GET that meets a draining (503) or
  dead replica is tried on the next one.
- No sticky sessions: every request carries its own token; rate limits,
  idempotency, the intelligence cache and lanes are in Redis; jobs,
  evaluations and vectors are in Postgres; files are in object storage;
  progress is in the job row and Temporal.
- Migrations take a Postgres advisory lock (`migrations/env.py`), held
  until they commit. Replicas starting together take turns, and each after
  the first finds nothing left to do.
- `X-Upstream` names the replica that answered, for `make scale-check`
  (the local stack only).

## Measured

On an isolated copy of the compose stack (its own project and network,
no host ports but the proxy's, no volumes), built from this branch, with
`--scale backend=3`:

- The three replicas started together. One ran all 13 migrations, and
  the other two waited for its lock, then found nothing to do. Each made
  sure of 13 monthly audit partitions and the default.
- 30 requests through the proxy: 10, 10 and 10 per replica.
- `POST /evaluate` with one Idempotency-Key, twice: the first went to one
  replica and the repeat to another. The repeat returned the same job
  (`Idempotent-Replayed: true`), and one job was created.
- A job's event stream, opened through the proxy on replica A. Replica A
  was stopped (`docker stop`, so SIGTERM): it drained, the stream ended,
  and the client's reconnect went to replica B. B sent the job's later
  changes through to its end. No sticky session was needed.
- Replica A was started again and was back in rotation without restarting
  nginx: 10, 10 and 10 again.

What the plan's "done when" asks, and where it stands:

- Three API replicas serve traffic behind the proxy: measured (above).
- Killing a worker mid-evaluation resumes from the last completed step:
  measured for ADR 0049 (`kill -9` during certification discovery; the
  rest ran on a second worker) and checked by `tests/test_workflows.py`.
- Wall-clock time per evaluation before and after: still open, as in ADR
  0049. It needs a live evaluation on Groq's free tier for each side, and
  is measured on a day the quota allows.

## Consequences

- Progress reaches the page within about a second, over one connection per
  watcher instead of a request every 3 s. Each open stream costs one small
  query a second on its process.
- A double click or a retried submission can no longer start a second
  evaluation while Redis is up.
- The audit log can grow for years: old months can be detached and
  archived whole, and a month's queries touch one partition. The chain's
  integrity no longer depends on a unique index.
- `jobs` and `evaluations` rows are small; the large JSON is in object
  storage, gzipped. Reading a finished job's result is one object-storage
  read.
- The API runs as any number of replicas behind nginx, with no sticky
  sessions.
- Inline mode (`WORKFLOW_ENGINE=inline`) is still for one process only: it
  runs evaluations inside the API process, and at start it recovers the
  documents that process left behind. Replicas need the temporal engine,
  which the compose stack uses.
- New: the `proxy` service, `make scale-up`, `make scale-check` and
  `make blobs-to-storage`; the `DATABASE_POOL_SIZE`,
  `DATABASE_MAX_OVERFLOW` and `WORKER_MAX_ACTIVITIES` settings; migration
  0013.
