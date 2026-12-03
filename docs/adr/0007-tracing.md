# ADR 0007: OpenTelemetry tracing and metrics, viewed in Grafana LGTM

- **Status:** accepted
- **Date:** 2026-12-03
- **Phase:** 6, item 1 (brought forward)

## Context

An evaluation crosses the API, the database, Redis and a dozen outside
services: Groq, EDGAR, yfinance and the scrapers. When one is slow or
fails, the structured logs (Phase 0 item 6) say *that* it
happened but not *where the time went*. Hosted APMs such as Datadog solve
this but cost money; CLAUDE.md allows only free and open-source tools.

## Decision

- **Instrumentation: OpenTelemetry**, the vendor-neutral standard, pinned at
  SDK 1.45.2 and instrumentations 0.66b2. Spans are created for:
  - FastAPI: every request except `/health`;
  - SQLAlchemy: connections and queries;
  - httpx: Groq, through LangChain;
  - requests: the scrapers and EDGAR;
  - Redis.

  FastAPI also records request metrics (count, duration, active requests).
  `app/telemetry.py` owns all of it.
- **Off by default** (`OTEL_ENABLED=false`). Tests and CI never export
  anything, and the test settings pin every `OTEL_*` value.
- **Export: OTLP over HTTP** to `OTEL_EXPORTER_OTLP_ENDPOINT`. Any OTLP
  backend works, so moving to Datadog, Honeycomb or Grafana Cloud later is a
  configuration change, not a code change.
- **Local backend: `grafana/otel-lgtm`** (0.41.0, pinned by digest). One
  container bundles Grafana, Tempo (traces), Prometheus (metrics) and Loki
  (logs), at about 1 GB of memory.
  - It sits behind the Compose profile `observability`, so a plain
    `make up` stays light. `make up-observability` starts it and switches
    tracing on.
  - Grafana runs with anonymous admin access, so every port is bound to
    `127.0.0.1`.
- **Log-to-trace link:** while a span is active, every log line carries
  `trace_id` and `span_id` (`app/log.py`). A log line leads to its trace
  in Tempo, and a trace's ID finds its logs.
- **Shutdown flushes:** the lifespan calls `shutdown_telemetry()`, so the
  last batch of spans and metrics isn't lost on a restart.

## Consequences

- **SQLAlchemy 2.1:** the instrumentation declares support only for
  SQLAlchemy < 2.1, including the newest release, 0.66b3. Its version check
  is skipped, because it only uses the core cursor-execute events, which are
  unchanged in 2.1. A test proves real spans come out. Revisit when an
  upstream release covers 2.1.
- **The evaluation job is not yet one trace of named steps.** It runs as a
  background task after `POST /evaluate` responds. Its database, Redis and
  outgoing HTTP calls are traced, but they aren't grouped under per-step
  spans (`resolve_entity`, `run_agent:compliance`, `meta_decide`…). That
  needs a few lines in `app/api/routes.py`, a protected file, so it comes as
  a separate change once approved.
- Logs still go only to stdout; Loki in the same container is unused for
  now. Shipping logs there through the OpenTelemetry logs bridge is a
  follow-up.
- Metrics export every 60 seconds (the SDK default). Set
  `OTEL_METRIC_EXPORT_INTERVAL` (milliseconds) for faster local feedback.

## Verification

A live run on 2026-12-03, with the backend on its own port, tracing on, and
otel-lgtm alone:

- **Tempo received the traces.** `GET /api/v1/evaluations` arrived as one
  trace: the request span (290 ms), a Postgres connect span (239 ms) and a
  `SELECT` span (28 ms), tagged `vendoriq-backend` with its version and
  environment.
- **Search works.** A TraceQL search on `resource.service.name` lists each
  route traced.
- **The log-to-trace link works.** The log lines of traced requests carried
  the same `trace_id`, and `/health` produced neither spans nor IDs.
- **Prometheus received the request metrics:**
  `http_server_duration_milliseconds` per route and status, and
  `http_server_active_requests`.
