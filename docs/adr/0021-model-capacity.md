# ADR 0021: Model capacity: knowing before an evaluation starts whether it can finish

- **Status:** accepted
- **Date:** 2026-12-23
- **Phase:** 2

## Context

The owner chose to stay on Groq's free tier, with no paid plan and no
other provider. So the account's limits are fixed, and the system has to
work within them.

### The limits, measured

These figures come from the `x-ratelimit-*` headers of real responses on
this account. They were not taken from documentation.

| Model | Requests per day | Tokens per minute | Other |
|---|---|---|---|
| openai/gpt-oss-120b | 100 | 8,000 | |
| openai/gpt-oss-20b | 100 | | |
| qwen/qwen3.8-27b | 100 | 8,000 | 1,000 output tokens per minute: a larger `max_tokens` is rejected outright ("Request too large") |

The account has no Llama models.

**The daily limit refills gradually, not at midnight.** It works like a
token bucket that refills at limit ÷ 24 h, which is one request every
14.4 minutes at 100 a day. Two measurements confirm this:

- With 86 requests left, Groq reported 3h21m36s until the limit was full
  again. That is 14 × 14.4 minutes.
- With 0 left, `retry-after` was 864 s, which is 14.4 minutes.

### What that means

An evaluation makes 10 requests to the 120b: five agents, two calls each.
**At most about 10 evaluations a day can run on the primary model.**

Until now the system learned that a daily limit was reached only when a
call failed part way through an evaluation:

- The agents that had not run yet fell back to the 20b (ADR 0019), or
  failed.
- The requests already spent were wasted.
- The certification judge had no fallback at all. In the third cert A/B
  run, the 20b's daily limit was used up, and recall fell from 8 of 8 to
  4 of 8.

## Decision

### 1. Read what is left from every response (`app/llm/capacity.py`)

- Every ChatGroq client shares one `httpx.AsyncClient` per event loop
  (`llm/config.py`). Its response hook reads two headers from each chat
  completion, `x-ratelimit-limit-requests` and
  `x-ratelimit-remaining-requests`, and records them per model.
- Observations are stored in Redis, so every API process sees them. A copy
  is also kept in memory for when Redis is down.
- The estimate is the last observation plus the refill since then, capped
  at the limit: `min(limit, remaining + elapsed × limit / 86400)`.
- A model with no observation yet is **unknown**, and unknown is allowed.
  The first call records the real figure.

### 2. Secure the whole evaluation before starting it (`POST /evaluate`)

`app/services/evaluation_capacity.py` lists what an evaluation needs:

| Need | Chain | Requests |
|---|---|---|
| analysis agents | 120b, then `AGENT_FALLBACK_MODELS` | 10, in units of 2 |
| certification checks | 20b, then `CERT_JUDGE_FALLBACK_MODELS` | 3 (web pages, search results when those pages prove too little, SEC filings; 2 before ADR 0024) |

How the check works:

- **Allocation order.** `capacity.plan` gives each need's requests to its
  chain's models, first model first.
- **Whole units.** Agent requests are given out two at a time, because an
  agent's two calls run on one model; one request left over on a model is
  no use to it.
- **Shared models.** A model in two chains (the 20b) is never promised
  the same request twice.
- **When the plan comes up short:**
  - The API answers **503 with `Retry-After`**. The wait is the time until
    the soonest model can cover the need, for example: "The AI models'
    daily capacity is used up for now, so this evaluation could not finish
    (analysis agents). Capacity refills gradually; try again in about 15
    minutes."
  - No job is created.
  - The organisation's hourly evaluation limit (ADR 0017) is checked
    *after* this, so the refusal costs the organisation nothing.
- **Holds.** An accepted plan is reserved as a **hold**:
  - Each hold is one Redis key per model, with a 30-minute expiry, so a
    crashed process's hold frees itself.
  - Every request the pipeline makes shrinks its hold, because from then
    on Groq's own remaining figure counts that request.
  - The pipeline releases the hold however it ends.
  - If the request fails after the plan (over the organisation's limit,
    or the job could not be saved), the hold is released at once.
- **One planner at a time.** Planning and reserving happen under a lock,
  so two evaluations starting together cannot both count the same last
  requests:
  - Inside one process the lock is an `asyncio.Lock`.
  - Across processes it is a Redis lock (`SET NX PX`, 10 s expiry, deleted
    only by the process holding it).
  - If the shared lock cannot be had within 5 s, planning goes ahead.
    Groq's own limit is still the final word.

### 3. Fallback chains that skip exhausted models

- `AGENT_FALLBACK_MODELS` (comma-separated) replaces
  `AGENT_FALLBACK_MODEL`.
  - The old name is still read, so a deployment that blanked it to turn
    fallback off keeps it off. If both are set, the new name wins.
  - The default is unchanged: `openai/gpt-oss-20b`.
- `CERT_JUDGE_FALLBACK_MODELS` gives the certification judge the same
  kind of chain. Default: `qwen/qwen3.8-27b`.
- At each fallback, a model known to have too few requests left is
  skipped:
  - Agents need 2 left.
  - The judge needs 1 left.
- On the judge, a daily limit moves to the next model. Every other failure
  is reported as before, as "unchecked", and no certification is claimed.
- A fallback agent still forces REVIEW (ADR 0019). The judge's fallback
  does not, because its findings pass the same quote checks.

### 4. Model profiles (`llm/config.py`)

Each model has a `ModelProfile`:

- **Output cap.** qwen is capped at 1,000 output tokens. Every request to
  it, including the "more room" retry, is clamped to that cap.
- **Reasoning effort.** The effort names the code uses are translated into
  the values each model accepts. qwen takes only `none` and `default`.
- **Fewer passages for the judge.** A model whose cap is below the judge's
  4,000-token budget is sent at most 8 passages instead of 16.
- **Breadth-first selection.** Passages are now chosen breadth first: every
  certification's first mention comes before any certification's second.
  - A smaller limit therefore never drops a certification just to repeat
    another.
  - When the passages fit under the limit, the selection is the same as
    before; a test pins this.
- **Every shipped chain model has a profile.** A test checks this.

## Evidence for the choices

### qwen as the judge's fallback

The setup: the 7 labelled fixture pages (`tests/fixtures/cert_pages/`),
with 8 certifications the vendor holds. "False claims" means
certifications reported that the vendor does not hold.

| Judge | Runs | Found (of 8) | False claims |
|---|---|---|---|
| Before ADR 0020 (old web extractor) | 3 | 7, 7, 7 | 0, 0, 0 |
| gpt-oss-20b (ADR 0020) | 3 | 8, 8, 4 | 0, 0, 0 |
| qwen3.8-27b, 8 passages | 2 | 8, 8 | 0, 0 |

- The old extractor missed the same certification in every run: an ISO
  27001 badge known only from its alt text.
- The 20b's third run lost 4 because its daily limit ran out part way.
  That is the failure the fallback chain now covers.

### qwen is *not* added to the agent chain

Same input (the test suite's standard state), scores out of 100:

| Agent | 120b (3 runs) | qwen (2 runs, identical) |
|---|---|---|
| financial | 55, 60 (third run's score not captured) | 85 |
| compliance | 100, 100, 95 | 100 |
| operational | 80, 70, 85 | 75 |
| reputation | 100, 80, 75 | 90 |
| strategic | 37, 40, 36 | 45 |

- On financial, qwen scored 25 to 30 points above every 120b run.
- One input is not enough to judge a model. qwen goes into the agent
  chain only if the evaluation harness (the next Phase 2 item) shows, over
  the golden cases, that it agrees with the 120b.
- Until then the agent chain stays 120b, then 20b.

## Consequences

- **An evaluation that cannot finish is refused up front**, with the time
  to wait, instead of failing half way and wasting requests. One that can
  finish only by using fallback models still runs, and goes to human
  review as before.
- **The judge no longer goes dark** when the 20b's daily limit is used up.
- **Live check.** One real call to qwen recorded limit 100 and remaining
  53, and the estimate read it back. This shows that the headers are
  present and that the hook fires through LangChain's client.

### Not covered

- **Document extraction.** It makes one 120b call per uploaded document.
  These calls are recorded but not reserved; an evaluation planned at the
  same moment can still be short by those calls.
- **Tokens per minute** (8,000) is not planned. Per-minute limits clear in
  seconds and are already waited out (ADR 0019).
- **Uneven retries.** A retry for an empty or cut-off answer makes an
  extra request that the plan did not count. When that happens the next
  call can reach the daily limit and fall back as before.
- **Without Redis** each process plans alone. Groq's limit is still
  enforced; only the up-front refusal becomes per process.

## Corrections to earlier records

Two statements in ADR 0020's Context were not measured:

- **"JumpCloud, Ping Identity and CyberArk came back empty."** The old
  pipeline had a search fallback for vendors without a stock listing, and
  it was not run on these three.
- **"Marketing, inherited certs and risk language got through."** This was
  never shown. On the labelled fixtures the old extractor made no false
  claims. Its measured weakness was recall: it found 7 of 8.

The ADR 0020 design stands on what was measured: 8 of 8 found when the
model was available, quote-checked evidence, and no false claims.
