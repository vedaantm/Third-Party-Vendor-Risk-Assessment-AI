# ADR 0026: A response cache makes eval replays repeatable and free

- **Status:** accepted
- **Date:** 2026-12-24
- **Phase:** 2, item 2
- **Builds on:** ADR 0022 (eval replay), ADR 0021 (model capacity)

## Context

Replay (ADR 0022) fixed the agents' *input*: a snapshot answers every
collector call. Their *output* still came from Groq on every run, and that
had two costs:

- **Results drift with no change.** case-001 (TCS), replayed twice from the
  same snapshot with the same prompts at temperature 0, scored a composite
  of 69.0 and then 74.0. A metric that moves on its own cannot say whether
  a change made VendorIQ better or worse.
- **Every run spends the free quota.** About 10 primary-model requests per
  case. The free tier allows 100 requests a day per model (ADR 0021), so
  a 100-case run would take ten days of quota, let alone one per PR.

The plan's requirement: unchanged prompts replay from a cache; only
changed prompts spend quota.

## Decision

### The key is the request exactly as sent

`CachingChatGroq` (app/llm/config.py) is what `get_llm` returns. With no
cache active it is ChatGroq unchanged. With one active (`caching()`, a
context variable), it builds the request with ChatGroq's own code
(`_create_message_dicts` plus the call's options), and the key is the
sha256 of that request as canonical JSON: every message, the model, and
every parameter, including temperature, max_tokens, reasoning effort and
the JSON schema of a structured call.

So the plan's `(prompt_hash, input_hash, model_id)` is covered without
having to decide what counts as "the prompt": editing a prompt, a
different snapshot, another model, or the doubled token budget of a
cut-off retry is a different request and therefore a miss. Nothing else
can be, because the key holds nothing but the request. Anything in it
that is not plain JSON is refused rather than turned into text, since an
object's text can contain a memory address and the key would then change
on every run. Dict order does not matter, and keys matched across
separate processes, so Python's per-process hash seed does not either.

### What is stored, and what is not

One JSON file per request, `tests/eval/llm_cache/<key[:2]>/<key>.json`.
Each holds the request and Groq's **raw** response; a hit is converted by
the same `_create_chat_result` code as a live answer. The files are
committed, so a PR that changes a prompt shows the new requests and
answers as a diff, and later CI runs, including fork PRs without secrets,
can replay without a key.

- **Stored:** responses, and a 400 `json_validate_failed`: the model's
  output did not fit the schema, which is an answer like any other. On a
  hit it is raised again as `CachedModelError`, with the same body, so the
  agents' cut-off handling (ADR 0019) reads its partial output exactly as
  it reads Groq's.
- **Not stored:** rate limits, context overflow, timeouts and server
  errors. They say nothing about the answer to the request.
- **Never:** the API key. The request holds no credential (a test checks
  this), and gitleaks scans the cache like the rest of the repo.

An entry is written whole or not at all (temp file plus rename). A file
that is unreadable, from an older format, or whose stored request is not
the request being made never answers: it is logged, counted and asked
again.

### Modes

`make eval-replay CASES=… CACHE=<mode>` (default `use`):

| Mode | A hit | A miss | Capacity secured first |
|---|---|---|---|
| `use` | replayed | calls the model, stored | yes |
| `only` | replayed | the case fails with `CacheMisses` | no: no request can be sent |
| `refresh` | ignored | calls the model, replaces the entry | yes |
| `off` | n/a | calls the model, nothing stored | yes |

In `only` mode a miss must fail the case. The pipeline turns an agent's
exception into a missing analysis (an incomplete REVIEW), which would
pass for a result, so the harness counts refusals and fails the case
when there are any. `only` replays also skip the pipeline's pacing
sleeps, which exist to stay under Groq's per-minute limits:
`assess(pace=False)`. A cached case-001 replay went from 75 s to under
one second. Live evaluations keep pacing; `pace` defaults to `True`.

Each run record has `model_calls`: hits, live calls per model, refusals
and unreadable entries. `--prune` (only with `--all`, after every case
finished) deletes entries no case used, so stale answers from old
prompts don't pile up in the repo.

### Only evals

Nothing in `app/` turns the cache on; a test fails if anything does. The
API's prompts carry clients' data, and a production evaluation must get
today's answer. A hit spends no tokens, so the per-org token meter
(ADR 0017) skips replayed generations. The capacity tracker needs no
change: it reads real HTTP responses, and a hit makes none.

## Consequences

- `make eval-replay … CACHE=only` gives identical results on every run
  with no key and no quota; that is the base of the Phase 2 "make eval
  twice, same numbers" check and of the CI gate (item 9).
- Filling the cache for a case costs one live replay (about 10 requests).
  This PR stores case-001; the other cases are added by running
  `make eval-replay ALL=1` when the day's quota allows. Cases already
  cached cost nothing.
- The consistency metric (item 5: the spread over 5 runs of a case) must
  measure the model, not the cache: it runs with `CACHE=off` or
  `refresh`.
- A cached answer is one sample of a model that varies (69.0 vs 74.0
  above). Replays are repeatable, not more accurate; deciding whether a
  prompt change helps still needs the metrics over many cases, and the
  consistency runs.
- The cached path repeats three steps of `ChatGroq._agenerate`.
  langchain-groq is pinned by the lockfile, and the tests run that path
  against the installed version, so an upgrade that changes those steps
  fails in tests rather than silently in an eval.
