# ADR 0041: Does RAG help? A retrieval ablation on ten golden cases

- **Status:** accepted
- **Date:** 2026-12-30
- **Phase:** 2b, item 6 (ablation)
- **Builds on:** ADR 0026 (response cache), ADR 0034 (smoke set), ADR 0036
  (retrieval traces), ADR 0037 (retrieval test set)

## Context

Each agent's prompt carries a knowledge-base block: the nearest industry
benchmark, and for three agents the nearest compliance requirements. ADR
0037 measured that this retrieval is often wrong:
- healthcare never gets its benchmark;
- every industry without a benchmark gets someone else's.

The plan asks whether the block helps at all: run the golden set with
retrieval on, off, and with k = 1, 3 and 5. Compare decision accuracy,
false-APPROVE rate and composite variance, and turn retrieval off in any
domain it does not help.

The main model (`gpt-oss-120b`) allows 100 requests a day on the free
tier, and one case costs 10 (five agents, two requests each). The whole
golden set at four settings, with repeats for variance, is months of
requests. The owner chose ten cases with every setting, and repeats on
three of them (about 420 requests, four to five days).

## Decision

1. **Ten smoke cases, fixed before the first run.** They cover every
   industry group of the retrieval set (software, SaaS, cloud, financial
   services, healthcare, IT services, manufacturing) and each decision:
   three APPROVE, three REJECT, four REVIEW. Their production answers are
   committed already, so k = 1 costs nothing.

2. **k means chunks per collection in the prompt.** `knowledge_base.retrieve`
   takes `top_k`, default 1, which is production unchanged (the recorded
   contexts still reproduce byte for byte). The knowledge base holds 5
   benchmarks and 3 compliance texts, so k = 5 is every benchmark, and
   compliance stops at 3. k = 3 and 5 extend what production retrieved,
   nearest first. A store that does not reproduce the recorded chunk
   stops the run instead of comparing a different context.

3. **One-agent settings come free and prove themselves.** Each agent sees
   only its own domain's data and context, and the meta-agent asks no
   model. So "off for the financial agent only" sends exactly requests
   that the k = 1 and all-off runs already sent. These 15 settings (off,
   k3 and k5 for each agent) are replayed through the real pipeline,
   cache-only. A miss would show that the independence does not hold,
   and is reported as a failure.

4. **The ablation's answers have their own cache folder.**
   `tests/eval/ablation/llm_cache/` holds the settings' first runs. It is
   read over the main cache, which it never writes, so:
   - the smoke gate's committed answers cannot change;
   - `make eval-replay PRUNE=1` cannot delete the ablation's answers.

   Composite variance needs the same request asked again. Each repeat has
   its own folder (`repeat-2/`, `repeat-3/`), never answered by the first
   run. The repeats cover k = 1 and off on three cases near a decision
   boundary (002, 046, 066), three runs each.

5. **The main model only.** The fallback model is switched off
   (`AGENT_FALLBACK_MODELS=`), so a used-up day never mixes another
   model's answers into a setting. A run counts only when a cache-only
   replay of it succeeds. Otherwise it is pending: the command exits 75
   and the next run asks only for what is missing.

6. **The verdict rule, per agent, fixed before the first run.** Each agent
   gets the setting with:
   - the fewest false APPROVEs;
   - then the most correct decisions;
   - then the most composites inside the expected range.

   Ties go to fewer chunks (off, k1, k3, k5): retrieval that does not
   measurably help is turned off, as the plan says. A setting is compared
   only when all ten cases ran under it. Composite variance is reported
   next to the verdict, not folded into it: three runs on three cases
   cannot rank settings.

## Consequences

- `make eval-rag-ablation` (`CACHE=only` for no model) writes
  `runs/<time>/ablation.json` and `.md`.
- Ten cases can show only large effects: one decision is 10 points of
  accuracy. A verdict that changes production must also pass the smoke
  gate on its 20 cases (`make eval-smoke`) before it ships. Applying one
  changes what an agent is asked, so it is a prompt change: the smoke
  answers for that agent are re-recorded, and the nightly answers go
  stale.
- The labels are drafts (`label_status: draft`): the accuracy is against
  draft labels, as every Phase 2 number is.
