# ADR 0022: Eval replay: record each case's input once, replay it through the production pipeline

- **Status:** accepted
- **Date:** 2026-12-23
- **Phase:** 2 (item 1, replay mode)

## Context

Today's eval (`tests/eval/run_eval.py`) reads whatever evaluation of a
vendor is newest in Supabase:

- **Two runs can't be compared.** Their inputs differ: yfinance figures,
  news, EDGAR filings and web pages change between runs, and so does the
  code that read them.
- **A score change has no clear cause.** It can't be put down to a
  prompt or agent change rather than to the web.
- **The input isn't kept.** Nothing records what an evaluation read, so
  a result can't be reproduced or examined later.

The pipeline itself was one function in `api/routes.py`. In that one
function it:

- read the outside world;
- updated the job;
- ran the agents;
- saved the evaluation to Postgres and Chroma.

An eval could not run it without a database, and could not feed it fixed
input.

## Decision

### 1. Split the pipeline into collect and assess (`app/orchestrator/pipeline.py`)

- **`collect(source, vendor, client_profile, org_id)`** gathers
  everything read from the outside world, through a `DataSource`:
  - financials;
  - sanctions and news;
  - certifications;
  - the RAG context for each of the five agents.
- **`assess(collected, …)`** runs the agents and the meta-agent, and
  builds the result. It does not change `collected`.
- **Production and the harness run the same code.** The API's background
  task wraps the two calls with job progress, the saved `Evaluation` row
  and the RAG copy. The eval harness calls exactly the same two functions,
  so an eval measures the code that ships, not a copy of it.
- **Behaviour is unchanged.** The existing pipeline tests pass unmodified
  except for where they patch the collectors and agents.
- **One difference: RAG context is now retrieved in `collect`,** for all
  five agents before the first one runs, instead of just before each
  agent. Retrieval never depended on an earlier agent's answer.
  `retrieve_context` swallows its own failures. The only exception it
  raises is a missing org (a programming error), and that now fails the
  run, where before it failed each agent in turn.

### 2. Three data sources (`app/orchestrator/sources.py`)

| Source | Used by | What it does |
|---|---|---|
| `LiveSource` | production | The real collectors, with the certification cache (read, then discover, then write if meaningful, as before). |
| `LiveSource()` + `RecordingSource` | `make eval-record` | The real collectors, with no cache, so a snapshot holds what today's code finds rather than an older run's result. Every call and its answer is kept. |
| `ReplaySource` | `make eval-replay`, `make eval-check` | Answers only from the snapshot. It never reaches the outside world. |

What keeps a replay honest:

- **Every call is matched by method and arguments.** If the pipeline asks
  for something the snapshot does not hold, for example compliance for a
  different industry, `ReplaySource` raises `SnapshotMismatch` and names
  what was recorded. A stale snapshot is never quietly answered with the
  wrong data.
- **The recording run sees what every replay sees.** Each recorded answer
  goes through JSON before the pipeline gets it. numpy scalars become
  numbers, dates become ISO strings, tuples become lists, and an unknown
  type is refused rather than stringified.
- **Replies are copies.** Each answer is a fresh copy, so a pipeline that
  changes its input cannot change the next replay.
- **Writes are atomic.** A snapshot is written to a temporary file and
  renamed, so a failed write never leaves half a snapshot. Keys are sorted
  and indented, so diffs are readable.
- **Recording is once.** `record` keeps an existing snapshot unless
  `--force` is given.
- **Snapshots are versioned.** Each one records:
  - `schema` (1);
  - `case_id`, `vendor_name`, `client_profile` and `org_id`;
  - `recorded_at`;
  - `code_version` (the git commit, with `-dirty` if `app/` had changes).

  A snapshot recorded for a different vendor name, client profile or org
  is refused with "record it again".
- **Evals run as their own organisation** (`EVAL_ORG`). No client's past
  evaluations reach the RAG context, and an eval stores nothing: run files
  go to `tests/eval/runs/` (git-ignored), never to Postgres or Chroma.
- **`check` and `replay` never open the RAG store.** The RAG module is
  imported only when a live retrieval runs, because opening the store
  seeds the real Chroma folder. A test checks this in a fresh interpreter.

### 3. The harness (`tests/eval/harness.py`)

| Command | Network | Model | Spends |
|---|---|---|---|
| `make eval-record CASES=… / ALL=1` | yes | the certification judge | ≤ 2 judge requests per case |
| `make eval-check` | no | no | nothing |
| `make eval-replay CASES=… / ALL=1` | no | the agents | about 10 primary-model requests per case |

- **Replay secures capacity first.** Before each case, replay secures the
  agents' requests the same way `POST /evaluate` does (ADR 0021). When the
  account cannot cover a case, the run stops with exit code 75 and says
  when to retry. It does not start a case it cannot finish.
- **CI checks the snapshots.** A test (`make check`) replays every
  committed snapshot through `collect`. A pipeline change that asks for
  something the snapshots don't hold fails in CI, not in an eval.

### 4. A client profile for each case

The golden cases had labels but no buyer. The labels assume one, because
dealbreakers and priorities change the outcome. `golden_dataset.json`
1.1 adds `default_client_profile`:

- a Financial Services buyer;
- a 3-year contract worth 2,000,000;
- medium risk appetite;
- the dealbreaker "active OFAC sanctions";
- SOC 2 Type II and ISO 27001 as nice-to-haves.

A case can override it with its own `client_profile`. The snapshot stores
the profile it was recorded with. Labels are unchanged.

## Consequences

- **Fixed input.** An eval run on a snapshot gets the same input every
  time. Its remaining variation comes from the models, which item 2's
  response cache addresses.
- **Captured in full.** Each snapshot holds the full input of one
  evaluation, about 12 KB for Okta. That makes it the basis for the
  later items:
  - the component metrics (certification recall);
  - the faithfulness judge;
  - Phase 2b's retrieval data;
  - Phase 3's poisoned-page cases.
- **Snapshots go stale on purpose.** They show the world as of
  `recorded_at`. Re-recording is a deliberate act (`FORCE=1`) and shows up
  in the diff.
- **Certification discovery is not evaluated by replay.** Its result is
  part of the snapshot. Its own A/B uses the labelled pages in
  `tests/fixtures/cert_pages/` (ADR 0020).

## What the free tier means for the rest of Phase 2

The plan's later items assume more model capacity than the account has.
At 100 primary-model requests a day (ADR 0021) and about 10 per case:

| Plan item | Requests | Days of the account's capacity |
|---|---|---|
| 20-case smoke set on each PR | 200 | 2 |
| 100-case nightly run | 1,000 | 10 |
| Consistency: 5 runs of each of 100 cases | 5,000 | 50 |

- The response cache (item 2) is therefore required, not optional: an
  unchanged prompt must cost nothing.
- Even with the cache, a change to one agent's prompt re-runs that agent
  on every case. That is 2 requests per case, so 40 for a 20-case smoke
  set.
- The nightly full run and the five-run consistency check need a decision
  before item 9. For example:
  - a smaller full set;
  - a rotating subset each night;
  - consistency measured on a few cases.
