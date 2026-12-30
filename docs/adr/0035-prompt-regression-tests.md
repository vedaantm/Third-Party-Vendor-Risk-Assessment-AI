# ADR 0035: Per-prompt regression tests with promptfoo, replayed from committed answers

- **Status:** accepted
- **Date:** 2026-12-29
- **Phase:** 2, item 8 (promptfoo)
- **Builds on:** ADR 0019 (rate limits and fallback), ADR 0026 (response
  cache), ADR 0029 (prompt registry), ADR 0034 (smoke set and CI gate)

## Context

The smoke set (ADR 0034) measures whole evaluations: did the decision,
the OFAC screen and accuracy hold. It can't say which rule of which
prompt broke. A change to the financial prompt can lower accuracy by
one case, and the case doesn't name the rule. The plan asks for
per-prompt tests that do ("the financial agent flags D/E above 3"), run
with `npx promptfoo eval` in CI.

Three constraints carry over from ADR 0034:

- CI calls no model. A pull request must not spend free-tier requests,
  and a fork has no key.
- The same input must give the same verdict on every run.
- What is tested must be what production sends. A copy of a prompt in a
  test file drifts from the real one.

## Decision

1. **promptfoo runs the production agent, not a prompt.** The provider
   (`backend/tests/promptfoo/provider.py`) is a promptfoo Python
   provider. For each test it builds the named agent from `app/agents`
   and runs it through `run_agent_with_retry`, as the pipeline does.
   The system prompt, the analysis request and the scoring request all
   come from `app/prompts`. promptfoo's own prompt field is a label and
   is never sent. A test therefore covers the registry version, the
   code that renders it and the structured-output call together.

2. **Every answer replays from a committed cache.** Model calls go
   through the response cache (ADR 0026). Its entries live in
   `backend/tests/promptfoo/llm_cache/`, not in the eval harness's
   folder, because `harness.py --prune` deletes every entry a full
   replay did not use and would delete these. CI runs in `only` mode:
   a missing answer fails the test and names the command that records
   it (`make eval-prompts-record`).

3. **The checks are deterministic and read structured fields.** Each
   test gives one agent a small made-up input that one rule in its
   prompt decides. It then checks score bounds, confidence bounds and
   whether a red flag matches a pattern (`asserts.js`). There is no
   LLM grader: it would need its own model calls, outside the cache,
   and could pass on one run and fail on the next. The fields checked
   are the ones the meta-agent uses, so a test and a real evaluation
   are decided by the same values. The checks have their own tests
   (`node --test asserts.test.js`).

4. **Vendors are fictional unless the test is about a real name.** A
   made-up vendor keeps the model's training knowledge out of the
   answer. One test uses a famous name with poor numbers, to check that
   the agent scores the data (grounding rule 4).

5. **The verdict comes from `report.py`, not promptfoo's exit code.**
   promptfoo exits 0 when a test errors, for instance when it has no
   cached answer or its provider fails to load. `report.py` reads
   promptfoo's JSON output and returns:
   - 0 when every test passed;
   - 1 when a check failed, a test errored, or fewer tests ran than the
     config defines;
   - 75 when the model's daily limit stopped some tests;
   - 2 when the results file is missing or unreadable.

   It writes the Markdown report that becomes the job summary and a PR
   comment.

6. **Only the main model's answers are kept.** Recording runs with
   `AGENT_FALLBACK_MODELS=` empty. The provider refuses any answer
   marked as a fallback or given by another model. A fallback answer
   would otherwise be stored and replayed as if it were the main
   model's.

7. **promptfoo is pinned in its own `package.json`**, installed with
   `npm ci --ignore-scripts`, with its telemetry, update check, sharing
   and remote generation switched off. It is MIT-licensed and needs no
   account.

8. **CI job *prompt regression tests*** in `eval.yml` always runs, so it
   can be a required check. It replays only when the change touches
   `backend/app/`, `backend/tests/promptfoo/`, the backend's
   dependencies or the workflow.

## Consequences

- A prompt change re-records about 2 requests per test of each agent it
  touches. All tests together need about 34 requests, which is a third
  of a day's free tier. A change one agent sees needs about 6 to 12.
- The checks match words in red flags (`debt|leverage|d/e`). A reworded
  prompt can make the model phrase a correct flag differently, and the
  test then fails. Widen the pattern when the new flag is right. Don't
  re-ask the model until the words fit.
- One recorded answer per test, at temperature 0, is a sample, not a
  rate. A test checks that the rule held on that input. It can't say how
  often the rule holds; the smoke set and nightly run measure that.
- 579 npm packages (about 670 MB) are installed in CI for this job only.
  The npm cache keeps installs short, and npm audit reported none
  vulnerable at install.

## Alternatives considered

- **promptfoo calling Groq directly with the prompt files.** It would
  test copies of the requests, not the two-step agent flow with its
  structured output. It would also spend live requests on every PR.
- **promptfoo's own result cache.** It is keyed on promptfoo's prompt
  and isn't committed, so CI couldn't replay it. The response cache
  already keys on the exact request.
- **An LLM-graded rubric (`llm-rubric`).** It is non-deterministic and
  outside the committed cache. The structured fields carry what the
  rules decide.
- **Plain pytest instead of promptfoo.** That is possible, and the gate
  logic is in Python anyway. promptfoo gives the plan's interface: a
  readable test file per prompt rule, filters
  (`--filter-pattern financial`) and a result viewer.
