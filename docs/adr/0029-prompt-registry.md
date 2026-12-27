# ADR 0029: Prompt registry, and what produced each evaluation

- **Status:** accepted
- **Date:** 2026-12-27
- **Phase:** 2, item 7 (prompt registry)
- **Builds on:** ADR 0019 (two calls per agent), ADR 0022 (replay), ADR 0026 (response cache)

## Context

The five agents' prompts were Python strings in `app/agents/`: a system
prompt per agent, the shared analysis request in `base_agent.py`, and
the scoring requests in `base_agent.py` and three agents. Some had other
prompt text mixed in: the certification equivalency rules and the
OFAC status lines in `compliance_agent.py`. Three newer prompts (the
certification judge and the two document extractions) were already
versioned files in `app/prompts/`.

Three problems followed:

1. **No record of what produced a score.** An evaluation stored its
   scores but not the wording that asked for them. After a prompt change,
   nothing told an old result from a new one.
2. **No versions.** Editing a string changed every later evaluation
   silently, and an eval could not compare the old wording with the new.
3. **Prompt changes hid in code changes.** The CLAUDE.md rule (a prompt
   change needs `make eval-smoke`) depended on a reviewer spotting that a
   diff touched one of the strings.

## Decision

### 1. Every agent prompt is a file in `app/prompts/`

`<name>.v<N>.md`, one per prompt:

| File | Was |
|---|---|
| `financial_system`, `compliance_system`, `operational_system`, `reputation_system`, `strategic_system` | each agent's `*_SYSTEM_PROMPT` (compliance's includes the equivalency rules) |
| `agent_analysis` | Step 1's request, in `BaseAgent._get_reasoning` |
| `agent_scoring` | Step 2's request for the financial and operational agents |
| `compliance_scoring`, `reputation_scoring`, `strategic_scoring` | those agents' own Step 2 requests |

Short texts that code picks between are one JSON file, an object of
strings: `compliance_ofac_status.v1.json` holds the line shown to the
model for each sanctions status (`load_texts`, class `Texts`).

**A file is its prompt exactly.** Only the newline that ends the file is
not part of it. The three existing files had been read with `.strip()`;
each is its text plus one final newline, so they read the same under
the new rule, and a test pins that.

The v1 files were written from the old strings by a script that copied
the literal parts from the source's syntax tree and turned each
`{expression}` into a placeholder. They reproduce the old strings byte
for byte, including blank first lines and the analysis request's
four-space indentation. Tidying that whitespace would change every
request, which makes it a prompt change for a later version, measured
by the eval gate. It is not part of a move.

### 2. Templates are strict

A template marks where a value goes with `{{name}}`. Code still formats
the data (which fields, `json.dumps`, a list as `str(list)`), as before.
`Prompt.render(**values)`:

- needs a value for every placeholder, and refuses any other name. A
  renamed placeholder fails at once rather than reaching the model as
  text;
- takes only strings, so formatting stays in code where it is visible;
- substitutes in one pass, so vendor text that looks like `{{x}}` stays
  text;
- treats single braces as text, so JSON examples need no escaping.

### 3. A released version is never edited

`app/prompts/prompts.lock.json` records the sha256 of every prompt
file's text. `tests/test_prompts.py` fails when a file is not in the
lock, differs from its entry, or is gone while the lock names it.
`make prompts-lock` adds new files and refuses (exit 1, nothing written)
when a locked file has changed or disappeared. A change is therefore a
new file with the next version. It shows up in review as a new file and
a new lock entry. That makes the CLAUDE.md rule easy to apply.

Old versions stay in the directory, because stored results name them.

### 4. Each evaluation records what produced it

- **Per agent:** the output stores `prompts`, the ids of every version
  its requests were built from (for example `["financial_system.v1",
  "agent_analysis.v1", "agent_scoring.v1"]`), next to the existing
  `model`.
- **Per evaluation:** two new columns on `evaluations` (migration 0011):
  - `prompt_hash`: one sha256 over every agent's prompt versions
    (`pipeline.PROMPT_HASH`, from `hash_prompts`). It is equal for two
    evaluations exactly when every text is equal. Order and repeats
    don't count.
  - `model_id`: the models the agents ran on, sorted and
    comma-separated. A fallback (ADR 0019) shows as a second model.
    NULL when no agent ran.
- Both appear in `GET /evaluations/{id}`, in the report with each agent's
  `model` and `prompts`, in the job result, and in every eval run record.
- Rows from before 0011 keep NULL. A guessed backfill would be false
  evidence.

`prompt_hash` covers the agents' prompts. It does not cover the
certification judge or the document extractions. Their results reach
an evaluation through collection and the certification cache, so a
cached certification may come from an older judge prompt. Recording
where each field came from is Phase 5's provenance item.

### 5. Code that formats data is guarded too

A request is wording plus data formatted by code. Changing that code
(which fields, their order, how a list prints) changes what the model
reads without changing a prompt file.
`test_each_agent_sends_exactly_the_recorded_request` pins the sha256 of
everything each agent sends for one fixed state, with the compliance
agent run once per OFAC status. The expected values were computed by
the old code on `main`. A new value means the model is asked
differently, and is a prompt change under CLAUDE.md. A further test
fails when an agent module loads a registry text that its prompt set
doesn't declare. Leaving one out would change requests without
changing `prompt_hash`.

## Measured

The move changed no request:

- **All 12 golden cases:** every agent's system prompt, analysis request
  and scoring request (120 messages) was captured with a stand-in model
  before and after. All 120 are identical byte for byte.
- **All four OFAC statuses:** the request sha256 for each agent was
  computed on `main` and on this branch. All 8 match.
- **End to end:** cases 001–003 replayed from the response cache with
  `CACHE=only`. The cache key is the exact request (ADR 0026). All 30
  model calls hit and none went live. Recommendations, composites and
  every agent score are equal to the runs before the change.
- **Mutation check:** 12 deliberate faults in the new code (skipped
  checks, a wrong newline rule, an undeclared text, an unsorted model
  list, a dropped column), and each one fails a test.

## Consequences

- A prompt change is a new file. It costs the eval gate
  (`make eval-smoke`), and the results say which version produced them.
- The v1 files keep the old whitespace. A cleanup is welcome as v2,
  through the gate.
- Saved model answers stay valid across this change: no requests
  changed, so no free-tier quota is spent re-asking.
- Prompt files are data the app loads at import. A missing or malformed
  file stops the app at start, not mid-evaluation.
