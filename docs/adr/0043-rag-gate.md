# ADR 0043: The RAG gate on pull requests that touch retrieval

- **Status:** accepted
- **Date:** 2026-12-30
- **Phase:** 2b, item 8 (CI gate)
- **Builds on:** ADR 0034 (smoke set and CI gate), 0037 (retrieval test
  set), 0042 (`make eval-rag`)

## Context

`make eval-rag` (ADR 0042) measures retrieval from committed data, with
no model, and gives the same numbers on every run. The plan's item 8 asks
for a check on pull requests that touch retrieval. It must fail when
context recall drops more than 5 points from `main`, or when any query
returns another tenant's past evaluation. Its deltas must go in the eval
comment the smoke set already posts.

Comparing two runs has a trap. The labelled retrieval set lives in the
repository, so a pull request can change the labels and the code
together. Comparing the two sides' headline numbers would then mix a
relabel with a retrieval change. A harder query added to the set would
look like a regression, and a label loosened to match a worse ranking
would hide one.

## Decision

1. **`tests/eval/rag_gate.py` runs the evaluation twice.** It runs once
   in-process, by the change. It runs again by the base commit in a
   temporary git worktree, with the base's own code, knowledge base,
   labelled set and locked dependencies (`uv run --locked`). The worktree
   code is shared with the smoke set (`smoke.base_checkout`), and it is
   removed even when a step fails.

2. **Retrieval is compared query by query, with the change's labels.** A
   query is matched by its collection, industry and agent, not its text,
   because a retrieval change may rebuild the text. Each side's own
   ranking of a matched query is scored with the change's label. The
   delta is then the change in the code and the knowledge base only.
   - A query only the change asks is counted as "new". It is in the
     absolute numbers, not in the delta.
   - A collection with no matched labelled query fails: a gate that
     cannot compare must not pass.

3. **The gates:**
   - **Context recall:** recall@1 more than 5 points below the base. Each
     collection is checked on its own, so a gain in one never pays for a
     loss in the other. Exactly 5 points passes; a float tolerance of
     1e-9 keeps 0.65 − 0.60 from counting as more than 0.05.
   - **Cross-tenant:** absolute. Any tenant query of the change that
     returns a past evaluation it must not see fails, whatever the base
     did. So does one that cannot run, since it proves nothing.
   - **Retrieval:** any retrieval query that fails.

   P@1, R@3, hit@3, MRR, the recorded contexts and RAGAS are shown as
   deltas, not gated. RAGAS is measured on the recorded contexts, so it
   cannot see a retrieval change. The report says so, so that an
   unchanged RAGAS score is not read as "retrieval is fine". A tenant
   check with fewer queries than the base is flagged for review.

4. **In CI it is a step of the existing *eval smoke set* job.**
   - It runs when the change touches the retrieval code (`rag_service`,
     `knowledge_base`, `chroma_paths`, the orchestrator's sources), the
     labelled set or its scripts, the dependencies, or the workflow.
     Every one of those paths also triggers the smoke set.
   - Its report is appended to the smoke set's, so the PR still gets one
     comment.
   - The job fails if either part fails. A gate failure is exit 1; a
     comparison that could not run (a git error, or the base's script
     crashed) is exit 2, and also fails.
   - The embedding model is kept in an Actions cache, so a run does not
     download it again.

5. **Exit codes** follow the smoke set: 0 pass, 1 a gate failed, 2 could
   not run. `make eval-rag-gate` runs the same comparison locally against
   `origin/main`.

## Consequences

- A change to retrieval cannot lower context recall by more than 5
  points, or return another org's past evaluation, without a red check.
- The check takes about a minute: one evaluation in-process, the base's
  in its own environment. It asks no model and uses no secret, so a fork
  gets it too (only the comment is missing there).
- Labels can be improved in the same pull request as the code without
  the gate misreading the relabel as a regression.
- A base commit from before ADR 0042 has no `ragas_eval.py`. The gate
  says "rebase on main" rather than passing without a comparison.
  `pull_request` events compare against the base branch's current tip,
  so this happens only on unusual bases.
- Checked by hand on 2026-12-30:
  - Against `main` with no retrieval change, every delta is ±0.00 and
    every gate passes.
  - With the industry removed from the benchmark query, benchmark context
    recall fell from 0.63 to 0.21. The gate failed with exit 1, and the
    report listed 323 of 465 recorded agent contexts as changed.
