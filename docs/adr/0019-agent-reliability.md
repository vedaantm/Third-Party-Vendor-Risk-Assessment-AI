# ADR 0019: Agent reliability — token budgets, strict output, rate limits

- **Status:** accepted
- **Date:** 2026-12-22
- **Phase:** 2

## Context

A live Okta evaluation finished with no compliance or strategic score.
Both agents failed in the scoring call, and the result page said nothing
about why. The logs showed:

- **Hidden reasoning used up the budget.** `openai/gpt-oss-120b` reasons
  before it answers, and that reasoning counts toward `max_tokens`. With
  1,500 tokens for the scoring call, compliance got 64 characters of
  JSON out and strategic got none. Groq rejected both outputs as
  `json_validate_failed`.
- **Rate limits.** Strategic also hit Groq's per-minute token limit
  (8K TPM on the free tier). The retry wrapper waited it out, but read
  only the seconds in "try again in 9m32.4s", so it would have waited
  32 s for a limit that clears in 9.5 minutes. A per-day limit can never
  clear within one evaluation.
- **Unclear failures.** A blank `GROQ_API_KEY` started the app fine and
  then failed every evaluation with "APIConnectionError: Connection
  error.". Raw exception text was the only message a user saw.

A product people rely on cannot silently drop two of its five analyses,
and must never put a made-up score in their place.

## Decision

### Token budgets and reasoning effort

`get_llm` takes `reasoning_effort` (Groq's `low` / `medium` / `high`).

- **Analysis step:** default effort, `max_tokens` 1,200 → 2,500. Here
  the reasoning is the work.
- **Scoring step:** `reasoning_effort="low"`, `max_tokens` 1,500 → 2,000.
  It only turns the analysis into the AgentOutput JSON. In a live check
  it used 63 reasoning tokens.

### Strict structured output

The scoring call sends the AgentOutput schema with `strict: true`. Groq
then constrains decoding to the schema (supported on gpt-oss-20b and
120b), so the JSON always parses and stays within its bounds; a live call
confirmed the bounds (score 0–100, confidence 0–1) are accepted.
`validate_agent_output` still runs as a second check.

*Correction (2026-12-22, ADR 0020):* strict mode is not a guarantee in
practice. Groq still rejected a gpt-oss-20b answer with one item outside
an enum (400 `json_validate_failed`). The agents' schema has no enums, and
a rejected answer takes the cut-off path above. The code-side checks are
what make the output safe.

### Output cut off: one retry, never a made-up score

Output cut off by `max_tokens` arrives one of two ways:

- a 400 `json_validate_failed` from Groq;
- a response with `finish_reason: "length"` and nothing parsed.

Either way the call is retried once on a copy of the model with twice the
budget and low effort. If the retry is cut off too, the old salvage
applies: score and confidence are kept only when both made it out, and
the result is flagged `truncated`, which forces REVIEW. Otherwise the
agent fails. It is then reported unavailable, its weight goes to the
other agents and the evaluation goes to REVIEW.

The analysis step gets the same treatment: an empty reply is retried once
with more room. If it is still empty the agent fails, and no score is
built on an empty analysis.

### Rate limits (`app/agents/retry.py`)

- **Per-minute limits:** wait as long as Groq says (the `retry-after`
  header, otherwise the "try again in 1h2m3.5s" text in any unit) plus
  1.5 s, capped at 60 s, up to 3 retries. With no figure, back off 3, 6,
  12 s, as before.
- **Daily limits:** a TPD or RPD message, or a wait over 60 s. The agent
  is not retried on the same model. It runs once more on
  `AGENT_FALLBACK_MODEL` (default `openai/gpt-oss-20b`, which has its own
  limits). ADR 0021 makes this a chain, `AGENT_FALLBACK_MODELS`, that
  skips models known to be out of requests. The result is marked `fallback: true` and records its
  `model`.
- **The meta-agent never decides a fallback evaluation automatically.**
  Any fallback agent forces REVIEW, just like truncation. Only an OFAC
  match or a hard dealbreaker can still reject.
  - Why: in a live check on the same input, the strategic agent scored
    40 on 120b and 14 on 20b. The fallback keeps an evaluation complete,
    but it is not trusted to approve.
- **No fallback, or the fallback is limited too:** the agent fails with
  `ModelQuotaExhausted`, e.g. "The AI model's usage limit
  (openai/gpt-oss-120b) is used up; it resets in about 10 minutes."
- **How the fallback model is chosen:** a context variable
  (`llm.config.using_model`). Agents read it when they build their LLMs,
  so the agent functions need no model argument, and concurrent
  pipelines don't see each other's override.

### Errors a user can act on (`app/llm/errors.py`)

`describe_failure` turns an exception into one sentence: bad key,
provider unreachable, rate limit, provider error, unusable answer, or
"Unexpected error (KeyError)". It is used in two places, and the logs keep
the full exception:

- the job's `error` field, which replaces `"<Type>: <message>"`;
- a new `agent_errors` map in the result: why each unavailable agent has
  no score.

The result also gains `agent_models` and `fallback_agents`. The result
page lists the reasons under the "did not complete" warning and shows a
separate warning for fallback agents.

`GROQ_API_KEY` must not be blank: the app refuses to start rather than
fail every evaluation.

## Consequences

- **Cost:** larger budgets reserve more tokens per call against the
  per-minute limit, and more calls now wait. The existing pacing in the
  pipeline (15 s, then 12 s between agents) stays.
- **More REVIEW outcomes:** evaluations run after the daily limit is used
  up go to REVIEW instead of failing or auto-deciding. That is the
  intended trade.
- **No prompt changes:** prompts are untouched, because the eval harness
  (`make eval-smoke`) does not exist yet. Scores still vary from run to
  run (e.g. reputation 80 vs 100 for the same input). Measuring and
  narrowing that is the eval harness's job in Phase 2.
- **Off switch:** `AGENT_FALLBACK_MODEL=` (blank) turns the fallback off.
  `AGENT_STRUCTURED_OUTPUT=false` still switches to the plain-text call
  for comparisons.
