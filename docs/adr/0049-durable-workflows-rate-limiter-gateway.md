# ADR 0049: Durable evaluation workflows, parallel steps, a model rate limiter and an LLM gateway

- **Status:** accepted
- **Date:** 2027-01-02
- **Phase:** 4, items 1–4
- **Builds on:** ADR 0019 (fallback models), 0021 (model capacity),
  0017 (per-org limits), 0022 (collect and assess), 0026 (eval response cache)

## Context

An evaluation ran one step after another inside the API process, as a
FastAPI background task. It slept for about 80 seconds that did nothing
useful:
- 15 s before the agents;
- 12 s before each of the five agents;
- 5 s inside certification discovery.

Those sleeps were guesses at Groq's per-minute limits. A restart of the API
lost every running evaluation, and the only way to run more of them was to
run more API processes.

## Decision

**A Temporal workflow (item 1).**
`EvaluateVendorWorkflow` (`app/workflows/workflow.py`) runs one activity
per step:

```
resolve_entity
├── fetch_financials ── ofac_screen     (sanctions need the industry)
└── discover_certs                      (alongside the above)
prepare_context                         (injection screen, RAG context, agents' state)
run_agent × 5                           (alongside each other)
meta_decide
persist                                 (or mark_failed)
```

*Activities.*
- Each has its own timeout and retry policy (`STEPS`).
- The long ones send a heartbeat every 10 s, and a missed heartbeat
  fails the step after 2 minutes. So a worker that dies mid-step is
  noticed within two minutes, and the step is retried.
- Errors a retry cannot fix are not retried: an exhausted model quota,
  a `ValueError`.
- A failure's readable reason, as `describe_failure` words it, travels
  with the error to the job row.

*Safe to repeat.* Every activity can run again without harm:
- readers only read;
- `persist` keeps an Evaluation row that already exists, and the RAG
  copy is an upsert by id;
- `mark_failed` never overwrites a completed job;
- the workflow id is the job id, and a second start is refused.

*Inputs.* Activities take and return plain JSON, which is what Temporal
stores in the history. `resolve_entity` fixes the chosen company in that
history, so a resumed evaluation reads exactly the company the user
picked. The directory lookup itself stays in the request, where an
ambiguous name can still be answered with 409 before anything is spent.

*The API's part.*
- POST `/evaluate` only starts the workflow and returns `workflow_id` (the
  job id). If the server can't be reached, it answers 503 with
  Retry-After and marks the job failed.
- GET `/jobs/{id}` asks the running workflow's `progress` query for the
  live step, and falls back to the job row.

*The worker.* It runs as `python -m app.workflows.worker`, a compose
service that scales on its own (`--scale worker=N`). On SIGTERM it lets
running steps finish, for up to 60 s.

*Two engines, one order.* The order of steps is written once, in
`app/workflows/steps.py`, a module with no I/O (it runs inside
Temporal's sandbox).
- `WORKFLOW_ENGINE=temporal`, the compose default, runs it on the worker.
- `WORKFLOW_ENGINE=inline` runs the same activity functions in the API
  process. The tests use it, and so can a laptop without Temporal.
- The eval harness keeps replaying `pipeline.collect()` and
  `pipeline.assess()`. They are built from the same step functions the
  activities call.

**Parallelism (item 2).**
- Collection runs financials-then-sanctions alongside certification
  discovery. The blocking scrapers (yfinance, HTTP) now run in threads,
  so "alongside" is real.
- The five agents run at the same time. Each gets its own copy of the
  state; no agent reads another's output (checked).
- Every fixed sleep is gone: `COOLDOWN_SECONDS`, `AGENT_SPACING_SECONDS`
  and the 5 s pause before web extraction.

**A rate limiter (item 3).** `app/llm/ratelimit.py` runs before every live
model request; a response-cache hit waits for nothing. One Lua script
takes from three Redis token buckets, all or none:

| Bucket | Default |
|---|---|
| The provider's requests per minute, per model | 30 |
| The provider's tokens per minute, per model | 8,000 |
| The org's requests per minute | 20 |

- A request's token cost is its prompt (4 characters a token) plus its
  `max_tokens`. That is how Groq counts it (measured: "Say ok" with
  max_tokens 20 took 93 of the 8,000).
- The token limit is replaced by Groq's own `x-ratelimit-limit-tokens`
  once seen.
- If a bucket is short, nothing is taken, and the caller sleeps for as long
  as the script says.
- A 429 still happens sometimes, for example from another client on the
  account. The provider's `Retry-After` then blocks the model for every
  worker, and `agents/retry.py` waits it out as before.
- If Redis is down, requests go straight through (the same trade-off as
  ADR 0017).

The model capacity hold (ADR 0021) is now spent by several workers at
once, so spending one request is an atomic Redis `DECR`. `spending()`
uses the hold without releasing it; `persist` or `mark_failed` releases it.

**An LLM gateway (item 4).** The LiteLLM proxy is a compose service, and
with `LLM_GATEWAY_URL` set the app calls only it. Its configuration is in
`infra/litellm/config.yaml`.

*What the gateway holds:*
- the Groq key;
- the model groups, named as the app names its models, with the aliases
  `reasoning` (gpt-oss-120b) and `extraction` (gpt-oss-20b);
- a Redis response cache for 24 h;
- a key with a budget: `make gateway-key`, $2 a day at list prices by
  default (Groq's free tier costs nothing, so this is a ceiling on use);
- the route to the local Ollama model (`local`).

*The app keeps its Groq client.* The request body is byte for byte what
it sent Groq, so every recorded eval answer stays valid. The smoke set
replays 200 of 200 calls from the cache, with the same metrics as main.
`app/llm/gateway.py` handles what differs, all measured against
LiteLLM 1.116:
- *The path:* the Groq client posts to `/openai/v1/chat/completions`,
  which the gateway answers with 500. A request hook rewrites the path
  to `/v1/…`.
- *Errors:* LiteLLM puts Groq's `json_validate_failed` code and
  `failed_generation` in `provider_specific_fields`, and `unwrap()` puts
  them back where the agents look.
- *Headers:* the rate-limit headers come through unchanged. A cache hit
  carries `x-litellm-cache-key`, and the capacity tracker skips it,
  since nothing was spent.

**Fallbacks stay with the app, not the gateway.** Measured: this LiteLLM
falls back to the next model even on Groq's 400 `json_validate_failed`.
That would replace the app's retry on the same model with more room by
another model's answer. So the gateway has no retries, no fallbacks and
no cooldowns.

The fallback chain Groq → local model runs through the app's own chains,
now ending in `local`:
- agents: `openai/gpt-oss-20b,local`;
- certification judge: `qwen/qwen3.8-27b,local`.

These chains act only on a daily limit, skip models known to be out of
requests, and mark the answer "fallback", which the meta-agent never
approves automatically. Without a gateway, `local` is left out of the
chains rather than sent to Groq. If the gateway is ever given fallbacks,
its `x-litellm-attempted-fallbacks` header still marks the result.

## Consequences

- A restart of the API or of a worker no longer loses an evaluation.
  Measured against the compose `temporal` service, with a real worker
  process (collectors and agents faked):
  - the worker was killed with `kill -9` during certification discovery;
  - a second worker ran discovery again, then the agents and the save;
  - financials and the sanctions check were not repeated;
  - the evaluation finished 140 s after the kill: the 2-minute heartbeat
    timeout, plus the 20 s the fake discovery takes.

  A SIGTERM instead lets the running step finish before the worker exits.
  `tests/test_workflows.py` checks the same on Temporal's test server.
- Wall-clock time per evaluation is now set by Groq's 8,000 tokens a
  minute, not by sleeps. An agent call reserves about 3,000 prompt
  tokens plus 2,500 `max_tokens`. The before-and-after timing of a live
  evaluation is measured when the day's Groq quota allows: the account
  had 5 of 100 requests left on gpt-oss-120b on the day of this change.
- Per-org fairness in the model queue: one org's burst can't take every
  request the provider allows.
- First run of the stack: `make up` writes the gateway's admin key, then
  `make gateway-key` writes the app's. The worker refuses to start
  without it and says so.
- Still local-only and shared through a volume: the Chroma folder (item 7,
  pgvector) and uploaded documents (item 8, MinIO). Several workers are
  safe for evaluations, whose Chroma writes are upserts, but Chroma
  itself isn't built for concurrent writers. That is what item 7 fixes.
- New services: `temporal` (UI on 127.0.0.1:8233), `worker`, `litellm`
  and `litellm-db` (which creates the gateway's database once), plus
  `ollama` under the `local-llm` profile (`make up-local-llm`, then
  `make ollama-pull`).
