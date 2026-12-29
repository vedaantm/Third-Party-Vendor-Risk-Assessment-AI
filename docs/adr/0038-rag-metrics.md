# ADR 0038: RAG metrics, and RAGAS as an eval-only dependency

- **Status:** accepted
- **Date:** 2026-12-29
- **Phase:** 2b, item 3 (RAGAS metrics)
- **Builds on:** ADR 0033 (faithfulness judge), ADR 0036 (retrieval
  traces), ADR 0037 (retrieval test set)

## Context

The plan asks for RAGAS metrics, with `ragas` pinned in a separate `eval`
dependency group, kept out of the production image:

- **Retrieval:** ID-based context precision and recall against the
  labelled set, plus hit@k and MRR.
- **Generation:** faithfulness of each agent's reasoning to the context it
  was given, response relevancy, and noise sensitivity (inject irrelevant
  chunks and check the score does not move).

What we found in RAGAS 0.4.4 (Apache-2.0):

- **ID-based precision and recall are only in the legacy API.** The
  maintained API (`ragas.metrics.collections`) does not have them. The
  legacy classes are now private (`ragas.metrics._IDBasedContextPrecision`),
  and both are plain set arithmetic.
- **Faithfulness and AnswerRelevancy live in `ragas.metrics.collections`.**
  They take a judge with a two-method interface,
  `generate(prompt, response_model)`. AnswerRelevancy also takes
  embeddings.
- **RAGAS's NoiseSensitivity needs a reference answer per question.** An
  agent's risk assessment has none.
- **RAGAS sends usage analytics** (`https://t.explodinggradients.com`)
  unless `RAGAS_DO_NOT_TRACK` is `"true"`. It reads the switch once and
  caches the answer.
- **Adding it brings about 30 packages**, among them `langchain-openai`,
  `openai`, `datasets` and `instructor`. uv keeps one lock file for every
  group.

## Decision

1. **RAGAS is in an `eval` group, and the image installs no group.**
   - `eval = ["ragas==0.4.4"]`, and `default-groups = ["dev", "eval"]`, so
     `uv sync`, `make check` and CI get it with no extra flag.
   - The Dockerfile syncs with `--no-default-groups` (was `--no-dev`, which
     would now let `eval` in). So does `make audit`'s export, which
     describes runtime dependencies.
   - The runtime set is the same 141 packages as before RAGAS. A test
     checks the Dockerfile and audit flags, and that the runtime export has
     no RAGAS-only package.

2. **Retrieval metrics are ours, checked against RAGAS's definitions.**
   `tests/eval/rag_metrics.py` has precision@k, recall@k, hit@k and MRR
   over the production ranking of every labelled query (ADR 0037), at
   k = 1, 3 and 5. k = 1 is what reaches a prompt today. A test compares
   precision and recall with RAGAS's `IDBasedContextPrecision` and
   `IDBasedContextRecall` on 60 random rankings at each k: the numbers are
   identical. Depending on private classes at run time would break on any
   RAGAS upgrade. Queries labelled "none" have no recall; they report how
   often something came back anyway.

3. **Generation metrics use RAGAS's maintained classes, with the judge
   passed in.** Each agent of a replay run is one sample:
   - the question: "What is the <agent> risk of <vendor>, and what in the
     data supports it?";
   - the answer: its reasoning and explanation;
   - the context: its exact analysis request, rebuilt the way the Phase 2
     judge rebuilds it (`faithfulness.contexts`). Item 5 then compares the
     two judges on identical input.

   A judge failure on one sample is reported with its reason, and the rest
   go on. The free judge and the local embeddings, through the response
   cache, are item 4. Until then the metrics are tested with a fake judge
   and fake embeddings.

4. **Noise sensitivity is the plan's definition: the score must not move.**
   `make eval-rag-noise CASES=...` replays each case twice: as recorded, and
   with one irrelevant chunk added to every agent's knowledge-base block.
   The chunk is the benchmark that ranks last for that agent's query,
   under the vendor's industry header, the way a retrieval mistake would
   show it. It reports each agent's score change, how many moved more than
   5 points, and any decision that changed. The noisy prompts are new, so
   the first run costs about 10 requests of the agents' model per case.
   The answers are cached, so later runs are free. `harness.replay` gained
   an optional `wrap(source)` to make this possible.

5. **Analytics are off, always.** `rag_metrics.py` sets
   `RAGAS_DO_NOT_TRACK=true` before RAGAS is imported. Tests check, in the
   same process and in a fresh one, that the switch reads true and that
   `track()` and the batcher's flush send nothing.

## Consequences

- **Retrieval, first scores** (`make eval-retrieval-metrics`):

  | | P@1 | R@1 | R@3 | hit@1 | MRR |
  | --- | --- | --- | --- | --- | --- |
  | Benchmarks | 0.63 | 0.63 | 0.83 | 0.63 | 0.76 |
  | Compliance requirements | 0.79 | 0.61 | 1.00 | 0.79 | 0.90 |

  - Healthcare: 0.00 at k = 1 (MRR 0.23).
  - Something comes back for all 55 "none" queries.
  - Taking 3 benchmarks would put the right one in the prompt for 83% of
    queries, against 63%. All 3 compliance texts would carry every rule
    that applies. Whether the extra text helps or misleads the agents is
    what the noise run and item 6's ablation measure.
- **Faithfulness and relevancy have no numbers yet.** They need item 4's
  judge.
- **Noise sensitivity has no numbers yet.** It needs about 10 model
  requests per case, from the same daily quota as the promptfoo recording,
  which is still running. It will be run once that is done.
- **RAGAS imports `langchain-community`**, which warns that it is being
  retired. It is eval-only; a RAGAS upgrade may drop it.

## Alternatives considered

- **RAGAS's private ID-based classes at run time.** They are fragile, and
  the parity test gives the same assurance.
- **RAGAS's NoiseSensitivity.** It needs reference answers, which agents do
  not have.
- **Keep `eval` out of the default groups and add `--group eval` to every
  command.** That means several places to remember (Makefile, CI) instead
  of one place to protect (the Dockerfile), and that one place is tested.
