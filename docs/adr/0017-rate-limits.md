# ADR 0017: Per-org rate limits and quotas

- **Status:** accepted
- **Date:** 2026-12-16
- **Phase:** 1, item 12

## Context

Each evaluation runs five agents and a meta-agent over a paid LLM API.
One org, or one runaway integration key (ADR 0015), could start hundreds
of evaluations and use up the whole account's quota, slowing everyone
else down. The plan asks for a Redis token bucket for evaluations per hour
and a daily LLM-token budget, per org.

## Decision

### Evaluations per hour: a token bucket

Per org, in Redis (`vendoriq:limits:evaluations:<org>`). The bucket holds
up to `EVALUATIONS_PER_HOUR` tokens (default 20) and refills
continuously, at that many per hour. `POST /evaluate` takes one; with
none left, the answer is

```
429  Retry-After: <seconds until the next token>
```

Why a bucket and not a fixed hourly counter: a quiet org can start a
burst at once, which suits a person evaluating a shortlist. And there is
no cliff at the top of the hour, where a counter would allow two hours'
worth in two minutes.

The read-refill-take is one Lua script, which Redis runs atomically, so
two requests at the same instant can't both take the last token. The key
expires once the bucket would be full again, so idle orgs cost nothing.

### LLM tokens per day: a counter

Per org per UTC day (`vendoriq:limits:llm_tokens:<org>:<date>`, kept two
days). A new evaluation is refused (429, Retry-After until midnight UTC)
once the day's total has reached `LLM_TOKENS_PER_DAY` (default
2,000,000). The budget is checked before the bucket, so a refused request
doesn't use up a bucket token.

How tokens are counted:

- `get_llm()` attaches a LangChain callback, `UsageMeter`, to every model.
  After each call it adds `total_tokens` to the current metering scope.
- Background work for an org runs inside `limits.metering(org_id)`: the
  evaluation pipeline, and document extraction. The scope adds its total
  to the day's counter when the work ends, even if it failed.
- Calls outside any scope (scripts, tests) count for nobody.

An evaluation already running is allowed to finish, so a day can go over
the budget by up to one evaluation's worth. Stopping mid-pipeline would
waste the tokens already spent and leave a half-finished job.

### When Redis is down: let requests through

Both limits fail **open**: they allow the request and log
`limits.unavailable`. The limits protect cost and fairness, not data, and
an evaluation refused because Redis restarted is a worse failure than an
hour without limits. Permissions fail **closed** (ADR 0013); limits don't.
The log event is what to alert on.

## Consequences

- Limits are the same for every org. Per-plan limits (Phase 8) can become
  a lookup by org, without changing how they're enforced.
- Only `POST /evaluate` is limited today. Uploads and reads aren't. A
  per-key request rate (e.g. 60 a minute) can reuse the same script.
- Tokens are counted after the fact, per call. A pipeline that crashes
  between calls has still counted what it used.
- With Redis down, nothing is counted either: those tokens aren't added
  later.
