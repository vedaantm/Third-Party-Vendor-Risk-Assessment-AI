# Running several API processes and workers

How to run VendorIQ as more than one process, and what limits it
(ADR 0050, ADR 0051).

## On the local stack

```bash
make scale-up                          # 3 API replicas, 4 interactive workers
make scale-up API_REPLICAS=5 WORKER_REPLICAS=2
make scale-check                       # which replicas answered 30 requests
```

The `proxy` service (nginx) is the API's address, `http://localhost:8000`.
Requests are spread across every `backend` replica, with no sticky
sessions. Bulk and monitoring workers scale on their own:
`docker compose up -d --scale worker-bulk=4`.

Replicas need `WORKFLOW_ENGINE=temporal` (the compose stack's setting).
Inline mode runs evaluations inside the API process and is for a single
process only.

## Database connections

Each process opens at most `DATABASE_POOL_SIZE + DATABASE_MAX_OVERFLOW`
connections. A worker raises its pool to `WORKER_MAX_ACTIVITIES`, one per
step it can run at once. With the defaults (5, 10 and 10):

| Process | Connections at most |
|---|---|
| API replica | 5 + 10 = 15 |
| Worker (any lane) | 10 + 10 = 20 |
| Start-up scripts (migrations, seed, backfills) | 1 each, then closed |

The total, across every process, must stay under the server's
`max_connections`, with room for the owner, backups and the LLM gateway's
database:

| Stack | At most |
|---|---|
| 1 API, 3 workers (one per lane) | 15 + 60 = 75 |
| 3 API, 4 + 1 + 1 workers (`make scale-up`) | 45 + 120 = 165 |

The compose Postgres allows 200. On a managed database, use its limit.
Supabase's session pooler, for example, allows fewer, so lower
`DATABASE_MAX_OVERFLOW` or use its transaction pooler
(`statement_cache_size=0` is already set for it).

## The audit log, by month

On Postgres, `audit_events` is partitioned by month:
`audit_events_YYYY_MM`, plus `audit_events_default` for anything outside
them. Every start runs `scripts/audit_partitions.py`, which makes this
month's partition and the next twelve. An event past them is not lost: it
lands in the default partition, and moves into its own month's partition
when that is made.

The app's role can use only `audit_events` itself, never a partition, so
row-level security always applies. The API refuses to start otherwise.

## Large results

A finished job's result and an evaluation's per-agent outputs are stored
gzipped in the document storage (`DOCUMENT_STORAGE`: the S3 bucket, or
the local folder), not in Postgres. Rows saved before that keep their
JSON column until `make blobs-to-storage` moves them.
