# ADR 0040: Validating RAGAS faithfulness against the labels and the Phase 2 judge

- **Status:** accepted
- **Date:** 2026-12-29
- **Phase:** 2b, item 5 (validate the judge)
- **Builds on:** ADR 0033 (faithfulness judge and its validation bar),
  ADR 0039 (free RAGAS judge)

## Context

`make eval-rag-judge` (ADR 0039) gives each agent a RAGAS faithfulness
score. A judge's score means nothing until it is shown to agree with
people. Phase 2 has a set made for this: 30 agent answers, split into 272
statements, each with a label (supported, unsupported or contradicted),
and the Phase 2 judge's verdicts on the same statements. The plan asks for
RAGAS's agreement with those labels and with the Phase 2 judge, and says
to trust only metrics that agree.

The labels in `labels.csv` were written by a model, not a person
(`make judge-agreement LABELLED_BY=model`). Phase 2 already decided that
model labels never validate a judge: two models agreeing shows only that
they agree.

## Decision

1. **Statement level: RAGAS judges exactly the labelled statements.**
   RAGAS's faithfulness first splits an answer into statements, then
   asks for a verdict on each. The first step makes its statements
   different from the labelled ones, so they cannot be compared one to
   one. `tests/eval/ragas_validation.py` therefore runs only the second
   step, with RAGAS's own prompt (`NLIStatementPrompt`, as
   `Faithfulness` sends it), on the 272 labelled statements against
   each example's context. RAGAS says 1 or 0, so it is compared on
   "supported or not". Its "0" covers both unsupported and contradicted.
   The numbers come from the Phase 2 judge's own `agreement` code:
   - kappa with its bootstrap interval;
   - the problems the labels flag, and how many RAGAS catches;
   - every disagreement.

   A statement RAGAS did not judge counts as a disagreement, as it does
   for the Phase 2 judge. When RAGAS returns a different number of
   verdicts than it was given statements, no verdict is matched to a
   statement by guessing: the whole example is unjudged.

2. **Output level: the whole score, as reported.** RAGAS's full
   Faithfulness score of each example, statement splitting included, is
   compared with the share of the example's statements the labels call
   supported, and with the Phase 2 judge's share. The comparison uses
   Spearman's rank correlation (ties take their mean rank) and the mean
   absolute difference. This is the number `make eval-rag-judge` prints,
   so it is the one that has to be shown to rank answers the way the
   labels do.

3. **The Phase 2 judge is read from the cache, never called.** Its
   verdicts on these 30 examples are cache entries (committed with this
   change). An example whose verdicts are not cached is left out of that
   comparison, and the report says how many were left out.

4. **The bar to trust RAGAS faithfulness is the Phase 2 judge's bar plus
   one, fixed before the first run:**
   - a person wrote the labels, and labelled every statement;
   - statement kappa ≥ 0.60;
   - the labels flag at least 5 statements, and RAGAS catches ≥ 80% of
     them;
   - output-level Spearman with the labels ≥ 0.60;
   - no RAGAS call failed, and the output level was measured.

   Every unmet condition is listed in the report. Answer relevancy has
   no labels, so it is reported and never trusted.

5. **Two steps, each with its own capacity check.** The free tier gives
   `gpt-oss-20b` 100 requests a day:
   - the statement verdicts take 30 requests (one per example);
   - the whole scores take 60 (two per example).

   The statement verdicts run first, because the bar is on them. The
   scores run only when the rest of the day covers them. Otherwise they
   are left pending: the report is written, the command exits 75, and
   the next run picks up from the cache. If the day runs out during the
   scores, none of them is reported, because a partial set would compare
   a biased sample. The ones already judged are cached.

## Consequences

- `make ragas-agreement LABELLED_BY=person|model` (`CACHE=only` for no
  model calls) writes `runs/<time>/ragas_validation.json` and `.md`.
- Until a person labels the 272 statements, every result says
  "Trusted: no". The RAGAS faithfulness numbers in `docs/evals.md` are
  reported as not validated.
- Labelling by a person settles both judges at once: run
  `make judge-agreement LABELLED_BY=person` and
  `make ragas-agreement LABELLED_BY=person` on the same `labels.csv`.
- The comparison costs no requests once cached. A change to RAGAS's
  prompt, or to the judge model, changes the requests: they miss the
  cache, and the run judges again.

## Result (2026-12-29, model-written labels)

Statement level, all 272 statements judged by both judges:

| Against the model's labels | RAGAS | Phase 2 judge |
| --- | --- | --- |
| Kappa (95% interval) | 0.21 (0.09 to 0.32) | 0.17 (0.05 to 0.29) |
| Flagged statements caught (of 49) | 45% | 61% |
| Precision of its flags | 32% | 27% |

RAGAS against the Phase 2 judge: 62% agreement, kappa 0.17. No judge
meets the bar, and the labels could not validate one even if it did. So
neither faithfulness number is trusted until a person labels the sheet.
The output level was left pending by the day's request limit.
