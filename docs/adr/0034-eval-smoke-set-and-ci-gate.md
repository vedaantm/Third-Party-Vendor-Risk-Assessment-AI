# ADR 0034: The eval smoke set and CI gate, replayed from committed answers

- **Status:** accepted
- **Date:** 2026-12-28
- **Phase:** 2, item 9 (eval smoke set and CI gate)
- **Builds on:** ADR 0022 (replay), ADR 0026 (response cache), ADR 0027
  (metrics), ADR 0029 (prompt registry), ADR 0033 (faithfulness judge)

## Context

The plan asks for an eval gate in CI. On pull requests that can change an
evaluation, it runs a 20-case smoke set and posts the metric diff. Each
night it runs every case and keeps the results. It fails on any false
APPROVE, on OFAC recall below 100%, or on accuracy more than 3 points
below `main`. It must also work for pull requests from forks, which
receive no secrets.

Four facts shaped the design.

- **The free tier cannot pay for a live smoke run on every push.** The
  agents run on `openai/gpt-oss-120b` at 100 requests a day. One
  evaluation is 10 requests (five agents, two steps each), so 20 cases
  are 200 requests: two days of quota for one push.
- **A live run is not repeatable.** The same prompt gives a different
  answer each time. A gate on a single live sample fails or passes by
  chance, and "identical numbers on two consecutive runs" is impossible.
- **Replay already exists and is exact.** The harness replays a recorded
  case through the production pipeline (ADR 0022). The response cache
  answers a model call only if the request is byte-for-byte one it has
  seen (ADR 0026). A replay whose requests are all cached is
  deterministic and needs no key.
- **The base must be measured with its own code.** Comparing against
  numbers saved somewhere else would compare against whatever was saved,
  not against `main` as it is.

## Decision

1. **The smoke set is 20 golden cases chosen for what they test**
   (`backend/tests/eval/smoke.json`, each with its reason): 4 APPROVE,
   7 REJECT, 9 REVIEW. The REJECTs include sanctioned vendors screened as
   an exact match and as a possible match, going-concern doubt, and a
   government buyer's FedRAMP dealbreaker. The REVIEWs include a private
   company, a name collision, a going-concern near miss and an OFAC false
   alarm. `tests/test_eval_smoke.py` checks the set still covers each of
   these kinds, from the dataset's labels and tags rather than the
   reasons' wording.

2. **The PR gate never calls the model.** CI replays the smoke set with
   `--cache only` from the committed snapshots and the committed response
   cache. A change that asks the model anything new (an edited prompt, a
   changed input, a new snapshot) fails with the instruction to run `make
   eval-smoke`. That command asks the model for what the cache lacks,
   using the primary model only (a fallback model's answer would be
   stored and compared as if it were the primary's). The author then
   commits the new files in `backend/tests/eval/llm_cache/`. Those files
   become part of the diff: what the model was asked and what it said,
   reviewable like code. Forks get the same check because it needs no
   secret.

3. **The base is replayed with its own code, from the same answers.** The
   runner checks out the PR's base commit in a temporary git worktree,
   copies in the head's cache, and replays the same cases there with its
   own `uv.lock`, pipeline, prompts and snapshots, in `--cache only`. The
   base's answers are the ones committed when it merged. An unchanged
   request gets the same answer on both sides, so any difference in the
   numbers comes from the change.

4. **The absolute gates cover every case the change replayed.** "No
   false APPROVE" and "OFAC recall 100%" are checked on all the head's
   cases. "Accuracy within 3 points of the base" and the table are
   computed over the cases both sides replayed, like with like. A case
   the base cannot replay never hides a failure in the head.

5. **The job always runs and decides in-job whether to replay.** A
   workflow-level path filter would leave a required check pending on a
   pull request that matched no path. The job instead looks at the diff.
   It replays when the change touches `backend/app/`,
   `backend/tests/eval/`, the backend's dependencies or the workflow
   itself. It is wider than the plan's `app/agents`, `app/prompts` and
   `app/services`: settings, the LLM layer and the orchestrator change
   evaluations too, and a wasted minute costs less than a missed
   regression.

6. **The nightly run replays every recorded case and keeps the results.**
   It is replay-only by default and reports cases the cache cannot
   answer, without failing on them. The report, the metrics as JSON and
   every run record are uploaded as an artifact kept for 90 days. With
   the repository variable `EVAL_NIGHTLY_LIVE=true` and the secret
   `GROQ_API_KEY`, it also asks the model for what is missing, until the
   day's free requests run out. Those answers go into a GitHub Actions
   cache for later nights. The PR gate never reads that cache.

7. **Running out of free requests is "retry later", not a verdict.** The
   runner stops asking the model, keeps the cases it finished, reports
   the rest as not tried, and exits 75. The nightly run reports what it
   has. A limit can also run out in the middle of a case: the pipeline
   then decides without the agents that got no answer, which is the
   production behaviour but not a baseline. The PR gate fails such a
   case by name; the nightly run lists it.

## Consequences

- `make eval` replays the smoke set in about 10 seconds with no key and
  gives the same numbers every time. Two consecutive runs are compared
  in a test (`test_two_replays_from_the_committed_cache_give_the_same_numbers`).
- A prompt change costs its author model requests once: about 40 for a
  change to one agent's prompt (20 cases, two calls each) and up to 200
  for a change every agent sees. Past 100 a day it takes more than a day.
  `make eval-smoke` exits 75 when the day's requests run out; running it
  again the next day continues where it stopped.
- The gate measures one sample per changed request. On 20 cases, one
  case is 5 points, so a single flipped case fails the accuracy gate. A
  change can therefore fail on sampling luck. The author can read the
  flipped case in the report. Asking the model again until it passes
  defeats the gate; an author who thinks a flip is noise should say so
  in the PR. Measuring spread needs repeated live runs, which the free
  tier cannot pay for at this size (the consistency metric, ADR 0027).
- Two pull requests can each pass and still merge into a state whose
  requests neither one cached. The nightly run on `main` reports those
  cases. The next pull request that touches evaluation code fails until
  someone runs `make eval-smoke`. Requiring branches to be up to date
  before merging closes this gap, at the cost of more rebases.
- The committed cache grows with every prompt change, about 10 files of
  a few KB per case per change. Stale entries can be pruned with `make
  eval-replay ... PRUNE=1`.
- The faithfulness gate stays "not measured" until the judge is
  validated against a person's labels (ADR 0033). The smoke runner
  applies it automatically once it is.

## Alternatives considered

- **A live smoke run in CI with the Groq key.** Rejected: 200 requests a
  run on a 100-a-day tier, numbers that change between runs, and no
  check at all for forks.
- **Saving `main`'s numbers as a baseline file.** Rejected: the file
  drifts from `main`'s code, and a stale baseline hides regressions or
  invents them. Replaying the base commit costs about a minute.
- **A smaller smoke set to cut cost.** Rejected: with fewer than about 4
  APPROVE and 5 REJECT cases, the false-APPROVE gate barely means
  anything. The cost of 20 cases falls only on changes that alter what
  the model is asked, and only once.
