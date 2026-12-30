# ADR 0042: `make eval-rag`, one RAG report from captured data, and the scaffold removed

- **Status:** accepted
- **Date:** 2026-12-30
- **Phase:** 2b, item 7 (replace the scaffold)
- **Builds on:** ADR 0036 (retrieval traces), 0037 (retrieval test set),
  0038 (RAG metrics), 0039 (free RAGAS judge), 0040 (judge validation)

## Context

`backend/tests/eval/ragas_eval.py` came from Phase 0:
- it called RAGAS's old `evaluate()` API on a `datasets` table;
- its only runnable path was a "demo" built from made-up captures of the
  golden dataset's `ragas_question` and `ragas_ground_truth` fields.

Its companion `run_eval.py` imported it, and read the newest live
evaluations from Supabase, the production database. Our rules forbid that
from tests, and ADR 0022 had already replaced it with replay. Nothing
called either file any more.

Items 1 to 5 of Phase 2b each built one measurement on committed data,
each with its own command. Item 8 needs one command, deterministic in
replay, to compare a PR with `main`.

## Decision

1. **`ragas_eval.py` is rewritten as one report over four parts,** each
   from committed data only: no model, no key, no network.
   - **Retrieval:** the labelled set through the production retrieval,
     with RAGAS's ID-based metrics. *Context recall* is recall@1, the
     share of the right chunks that reach the prompt, since production
     puts the top chunk of each collection in it. This is the number
     item 8 gates.
   - **Tenancy:** the set's tenant queries. *Cross-tenant results*, past
     evaluations of another org or ones the query may not see, must be 0.
   - **Recorded contexts:** every recorded case's retrieval run again,
     against what its agents were given.
   - **Generation:** RAGAS faithfulness and relevancy of the judged cases
     (006 and 033), replayed and judged from the cache. ADR 0040 found
     neither judge agrees with the labels, so these numbers are marked
     not validated and never gated.

2. **Two runs write byte-identical JSON.** The JSON holds no time, path
   or record, only the measurements. The run folder's name carries the
   time.

3. **What fails, and what is only reported:**
   - fail (exit 1): a cross-tenant result, or a retrieval query that
     failed;
   - report: a recorded context that no longer reproduces. It means the
     change alters what those agents are asked, which is what a retrieval
     change does, so their answers must be recorded again with
     `make eval-smoke`;
   - report: generation that cannot be replayed or judged from the cache.

4. **`run_eval.py` and the demo mode are deleted.** The golden dataset
   keeps its `ragas_*` fields as label notes. Removing them would rewrite
   all 93 cases for no gain, and they could serve a reference-based
   metric later.

## Consequences

- `make eval-rag` takes about 16 seconds and is what item 8's CI gate
  runs on PRs that touch retrieval.
- The individual commands (`eval-retrieval`, `eval-retrieval-set`,
  `eval-retrieval-metrics`, `eval-rag-judge`) stay for drilling into one
  part.
- A newly judged case joins the generation part by adding it to
  `GENERATION_CASES`, after `make eval-rag-judge` has judged it.
