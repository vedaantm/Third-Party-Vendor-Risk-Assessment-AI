# ADR 0039: A free, cached judge and local embeddings for RAGAS

- **Status:** accepted
- **Date:** 2026-12-29
- **Phase:** 2b, item 4 (free judge and embeddings)
- **Builds on:** ADR 0026 (response cache), ADR 0033 (faithfulness
  judge), ADR 0038 (RAG metrics)

## Context

RAGAS's Faithfulness and AnswerRelevancy (ADR 0038) need a judge model,
and AnswerRelevancy also needs embeddings. The plan sets four conditions:
- the judge runs on Groq;
- it is a different model from the agents', so it does not grade its own
  answers;
- embeddings run locally, on the MiniLM model Chroma already uses;
- judge calls go through the Phase 2 response cache.

RAGAS's own clients talk to OpenAI-style endpoints through `instructor`,
outside our response cache. Their maintained metrics accept any judge
with two methods, `generate(prompt, response_model)` and its async twin,
and any embeddings with `embed_text`/`aembed_text`.

## Decision

1. **The judge is `openai/gpt-oss-20b` at low reasoning effort, with
   3,500 output tokens.** It is the Phase 2 judge's model, for the reasons
   that judge measured on this account (ADR 0033):
   - it is free, and not the agents' `openai/gpt-oss-120b`;
   - Groq gives it strict structured answers;
   - qwen is refused more than 1,000 output tokens, too few for a list of
     verdicts;
   - at low effort an answer fits the model's 8,000 tokens a minute.

   It has its own daily quota, so judging never takes the agents'
   requests.

2. **The judge goes through our client, not RAGAS's.**
   `tests/eval/ragas_judge.py` implements RAGAS's judge interface on
   `get_llm`, which is the cached Groq client, with
   `with_structured_output(response_model, method="json_schema",
   strict=True)`. With an eval response cache active, each request is
   answered from `tests/eval/llm_cache/` when it was asked before, and
   stored when it was not, as the agents' and the Phase 2 judge's are.
   RAGAS's prompts are part of the request, so a RAGAS upgrade that
   changes them asks again instead of reusing old answers.

3. **Rate limits are handled as the Phase 2 judge handles them.**
   - A short rate limit is waited out, up to 3 times.
   - A used-up day raises `JudgeUnavailable`. The run stops with exit 75,
     and what was judged is cached, so the same command goes on later.
   - Before each case, the run reserves its requests
     (`capacity.secure`: 3 per agent).
   - Any other error is reported on that sample and the run goes on.
   - In `--cache only` mode nothing reaches the model: an answer the cache
     lacks is an error row, and the command exits 1.

4. **One relevancy question per answer.** RAGAS's default generates three
   and averages them. One is a third of the cost on a free daily budget:
   3 requests per agent answer instead of 5. The setting is part of
   `JUDGE`, the record of what produced a score, so scores made with
   another setting are never compared with these.

5. **Embeddings are local.** `make_embeddings()` wraps Chroma's
   `ONNXMiniLM_L6_V2`: 384 numbers per text, the same every run, and no
   network after the model's first download.

## Consequences

- **The first real run** (`make eval-rag-judge` on smoke cases 006 and 033,
  10 agent answers) made 30 judge calls and used about 56,700 tokens. From
  the cache, with no key, it gave identical scores and made no calls:

  | Agent | Faithfulness | Answer relevancy |
  | --- | --- | --- |
  | compliance | 0.69 | 0.65 |
  | financial | 0.54 | 0.70 |
  | operational | 0.72 | 0.83 |
  | reputation | 0.56 | 0.68 |
  | strategic | 0.53 | 0.62 |
  | **all** | **0.61** | **0.70** |

  These are two cases only, and the judge is not validated yet. Item 5
  compares it with the 30 human-labelled examples and the Phase 2 judge
  before any of these numbers is trusted.
- **About 5,700 tokens per agent answer.** At 200,000 tokens a day that is
  about 35 answers, or 7 cases, a day. The 30 labelled examples (item 5)
  fit in one day. The 20 smoke cases take about three.
- **The judge's answers live in the shared eval cache.** `make eval-replay
  ALL=1 PRUNE=1` deletes every entry the replay did not use, including
  judge answers, as it already did for the Phase 2 judge's. Pruning is
  manual only; nothing automatic runs it.

## Alternatives considered

- **RAGAS's `llm_factory` with Groq's OpenAI-compatible endpoint.** It is
  simpler, but bypasses the response cache, so a replay would ask the
  model again and could get different scores.
- **Another free model as the judge** (llama, qwen). Groq does not give
  them strict structured answers, or gives too few output tokens on this
  account.
- **RAGAS's default of three relevancy questions.** It costs 5 requests per
  answer instead of 3, for a metric the plan does not gate on.
