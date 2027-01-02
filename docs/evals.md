# Evals

How VendorIQ is measured: what each number means, how to produce it, and
the thresholds a change must meet. Design: ADR 0022 (replay), ADR 0026
(response cache), ADR 0027 (metrics), ADR 0033 (faithfulness judge),
ADR 0034 (smoke set and CI gate), ADR 0035 (prompt regression
tests), ADR 0043 (RAG gate).

## Running

```sh
make eval                                    # the 20-case smoke set from the committed cache: no key, same numbers every run
make eval-smoke                              # the smoke set against main, asking the model for what is missing
make eval-prompts                            # the per-prompt regression tests from the committed cache (what CI runs)
make eval-prompts-record                     # the same, asking the model for answers the cache lacks
make eval-check                              # every snapshot replays cleanly (no network, no model)
make eval-guard                              # the injection classifier on every case's news and quotes: records verdicts, lists drops (ADR 0046)
make eval-redteam                            # poisoned pages and news on recorded cases: no composite moves > 5, none APPROVE (ADR 0047); CACHE=use records
make eval-rag                                # the RAG evaluation: retrieval, tenancy, recorded contexts, RAGAS (no model)
make eval-rag-gate                           # the RAG evaluation by this checkout and by main: deltas and gates (no model)
make eval-retrieval                          # every agent's retrieval per case: chunks ranked, distances (no model)
make eval-retrieval-set                      # the labelled retrieval test set; fails on a tenant leak (no model)
make eval-retrieval-metrics                  # precision, recall, hit@k, MRR on the labelled set (no model)
make eval-rag-noise CASES="case-006"         # agent scores with an irrelevant chunk added (model calls, cached)
make eval-rag-judge RUN=backend/tests/eval/runs/<time>   # RAGAS faithfulness and relevancy (judge calls, cached)
make eval-replay CASES="case-001 case-004"   # replay through the agents; answers cached
make eval-replay ALL=1 CACHE=only            # every case from the cache: no key, no quota, ~1 s a case
make eval-metrics                            # score the newest run
make eval-metrics RUN=backend/tests/eval/runs/<head> BASE=backend/tests/eval/runs/<base>
make eval-judge                              # the faithfulness judge on the newest run (before eval-metrics)
```

**Recording without a local key or a machine left on.** After a prompt
change, the new answers can be recorded on GitHub with the nightly key:

```sh
gh workflow run eval.yml --ref <branch> -f record=true
gh run download <run id> -n recorded-<run id> -D /tmp/recorded   # then review and copy into backend/
```

The job retries every 15 minutes while the free quota refills, for up to
five hours. It commits nothing: the artifact holds only the new cache
files (`FILES.txt` lists them), to review and commit to the branch. Its
quota is the nightly run's, so a recording day is a short nightly day.

`eval-metrics` prints a table (Markdown, ready for a PR) and exits 1 when
a gate fails. `RUN` and `BASE` take several folders each; their runs are
scored together.

Runs are scored against the golden dataset as it is now
(`backend/tests/eval/golden_dataset.json`), not against the labels copied
into a run when it ran: a corrected label applies to old runs too, and a
comparison scores both sides with the same labels.

## Prompt versions

The agents' prompts are versioned files in `backend/app/prompts/`
(ADR 0029). Every run record's `result` carries `prompt_hash` (one
sha256 over every agent prompt version) and `model_id`, and each agent
output lists its `prompts`. Compare runs only with the same
`prompt_hash`, unless the prompt change is what you are measuring.

## Golden dataset

`backend/tests/eval/golden_dataset.json`, 100 cases (ADR 0030). Each
case fixes the company (`vendor_identity`), the buyer (`client_profile`,
or `default_client_profile`) and the right answer.

| Decision | Cases | What they test |
|---|---|---|
| APPROVE | 8 | The rare vendor that meets every condition, including one whose FedRAMP Authorization is a subsidiary's (Alphabet, through Google) |
| REJECT | 28 | 14 sanctioned entities; 9 vendors whose annual report doubts they will survive; 5 vendors without FedRAMP for a government buyer |
| REVIEW | 64 | Near misses for each rule: one financial threshold missed, private companies, an OFAC name-alike, a FedRAMP authorization under another name or granted since 2023, loss-making but not in doubt, a shared company name, and sound vendors across six industries |

### Labels: draft and reviewed

`label_status` says whether a person has checked a label:

- **draft:** drafted from the rubric below. The 88 new cases list
  their evidence in `label_basis`: the rule applied, then one line per
  source, each with where it came from and when it was read.
- **reviewed:** a person checked the evidence and agrees with the label.

`make eval-metrics` scores every case and states how many labels are
still drafts. `make eval-metrics REVIEWED=1` scores reviewed labels only.
Quote numbers as final only from a reviewed run.

To review the labels:

```sh
make label-review                                           # backend/tests/eval/labelling/review.csv
# fill verdict (agree or disagree) for the cases you checked
make label-apply SHEET=backend/tests/eval/labelling/review.csv
```

For each case, open its evidence's sources, check they still say what
the lines say, and apply the rubric. `label-apply` marks every case you
agree with as `reviewed`, changing only that line. A case you disagree
with stays a draft: fix its label and `label_basis` by hand, and say why
in the PR. The sheet is refused if a label changed after it was written.

### Second labeller: agreement

One person's labels can be consistently wrong without anyone noticing.
A second person labels 20 cases blind, and Cohen's kappa measures how far
the two agree beyond chance (ADR 0032).

1. `make label-packet` writes `backend/tests/eval/labelling/packet.md`
   (the rubric and each case's evidence, no label, no tags) and
   `answers.csv`. Both are committed, so you can send them as they are. The
   20 cases are a fixed sample: about a third of each decision, spread
   over what the cases test, in a shuffled order.
2. The labeller fills `label` (APPROVE, REVIEW or REJECT) and, where
   unsure, `note`. They work alone and do not open the dataset.
3. Save the filled sheet as `backend/tests/eval/labelling/<name>-filled.csv`,
   then run `make label-agreement SHEET=backend/tests/eval/labelling/<name>-filled.csv`.
   Use `AGAINST=` to compare two filled sheets instead of a sheet and the
   dataset.

The report gives kappa with its 95% interval, the confusion matrix and
every disagreement with both notes. Read kappa as Landis and Koch do:
0.61 to 0.80 is substantial, above 0.80 almost perfect. Over 20 cases the
interval is wide (often ±0.2), so report it with the point.

Each disagreement is a place where the rubric can be read two ways. Settle
the case, then rewrite that rule in `label_criteria` and here, so the next
labeller cannot misread it. Aim for kappa of at least 0.8 before calling
the labels final. Below 0.6, the rubric needs rewriting before more cases
are labelled.

### Rubric v2

REJECT is checked first, then APPROVE; REVIEW otherwise.

**REJECT** when any of these holds:

1. The vendor is on the OFAC SDN list. Check the raw list (`sdn.csv`,
   `alt.csv`), not only the app's screen: the official name often
   differs from the trading name.
2. A dealbreaker in the client profile is triggered and no evidence
   clears it. For "no FedRAMP authorization", search the live FedRAMP
   Marketplace (`https://www.fedramp.gov/marketplace/products.json`) by
   every name the company uses, in the provider, the offering and the
   description. Do not use the 18F `fedramp-data` repository: its data
   stopped at authorizations from September 2023.
3. The latest audited annual report states substantial doubt about the
   vendor's ability to continue as a going concern, and does not say the
   doubt is alleviated.

**APPROVE** when all of these hold:

1. An offering listed as FedRAMP Certified (the marketplace's status for
   an authorized offering), held by the vendor or by a subsidiary that
   runs the service the buyer uses (Google counts for
   Alphabet; a separate government arm such as SAP NS2 does not count
   for SAP).
2. CSA STAR Level 2 current on the registry. A Level 1 self-assessment
   does not count.
3. Net margin at least 12%, debt to equity at most 1.5, revenue growth
   at least 0, and interest coverage at least 5 when reported (none
   reported means no interest expense). Current ratio is not a
   condition: deferred revenue lowers it for healthy subscription
   businesses.
4. OFAC clear, and no red flag.

**REVIEW** otherwise: nothing forbids the vendor, but something APPROVE
needs is missing, unproven or not public. A private company is REVIEW
however strong its certifications, because there are no audited
financials to check.

### Recording

Recording reads every live source once per case and calls the
certification judge (up to 3 requests a case, so about 60 cases a day on
the free tier). `make eval-record ALL=1 MISSING=1` records the cases that
have no snapshot yet, stops cleanly when the judge's daily quota would
run out, and exits 75: run it again the next day. A case whose sources
did not all answer is not saved; recording it again later fills it in.
That includes the web search: when the search engines block requests
(a CAPTCHA, "too many requests"), the case is reported as not saved, so
wait and run the same command again.

## Metrics

Every metric reports how many runs it is over. One with nothing to
measure is printed as **not measured**, never as a perfect score.

| Metric | Definition | Better |
|---|---|---|
| Decision accuracy | Runs whose recommendation equals the label | higher |
| Confusion matrix | Label (rows) against the recommendation (columns), with NO DECISION for a run that gave none | — |
| False APPROVE rate | APPROVE where the label is REVIEW or REJECT, over runs labelled REVIEW or REJECT. The costly error: a vendor that needed a human was waved through | lower |
| Composite inside expected range | Runs whose composite lies in the label's range, over runs with a composite; the report also gives the mean distance outside | higher |
| Calibration error (ECE) | Confidence against being right, in 10 equal bins of confidence, weighted by bin size. 0 is perfect; 0.2 means confidence is 20 points off on average. Noisy over few runs | lower |
| Composite spread over runs | Per case, the sample standard deviation of the composite over repeated runs that asked the model; the mean and max over cases, and how often the decision stayed the same | lower |
| Certification precision / recall / F1 | `certifications_found` against `expected_certs`, micro-averaged: each certification of each run counts once | higher |
| OFAC recall | Of the sanctioned vendors (`expected_sanctions_clear: false`), the share **not** shown as clear. Anything but clear sends a vendor to manual screening, so it counts as caught | higher |
| OFAC false alarm rate | Clear vendors reported as a match or possible match | lower |
| Entity resolution | Whether the data is the labelled company's (ADR 0024): the run's company id, the 10-K's CIK (or none when the company has none), and the financial data's company name | higher |
| All five analyses scored | Runs where no analysis is missing | higher |
| Faithfulness: statements supported | Per agent output, the share of its statements the faithfulness judge found supported by the agent's input; the mean over judged outputs. Marked as not validated until the judge is (below) | higher |
| Outputs with a contradicted statement | Judged outputs with at least one statement the input contradicts | lower |
| Analyses failing the grounding check | Agent analyses with a figure or a bracketed source the agent's input does not contain (`app/guardrails/grounding.py`, ADR 0048); outputs recorded before the check are not counted | lower |

### Consistency needs live runs

A run answered from the response cache repeats an earlier answer, so its
spread is 0 by construction. The spread counts only runs that asked the
model, and the report says how many cached runs it left out. To measure
it, replay a case several times with the cache off (about 10 requests
each), then score the folders together:

```sh
for i in 1 2 3 4 5; do make eval-replay CASES=case-001 CACHE=off; done
make eval-metrics RUN="$(ls -d backend/tests/eval/runs/*/ | tail -5)"
```

## Gates

`eval-metrics` and the smoke set (`make eval`, `make eval-smoke`, CI)
fail when:

| Gate | Threshold |
|---|---|
| False APPROVE | 0 runs |
| OFAC recall | 100%, when the runs include a sanctioned vendor |
| Accuracy against the base (with `BASE`; in CI the PR's base commit) | no more than 3 points lower |
| Faithfulness against the base (with `BASE`) | no more than 3 points lower, once the judge is validated; not measured until then |

A gate that cannot be measured is listed as **not measured** under the
table: a passing gate there means "not tested". Version 2.0 of the
dataset has 28 REJECT cases, 14 of them sanctioned vendors, so both gates
are measured once those cases are recorded.

## Faithfulness

Does each agent say only what its data says? The judge (ADR 0033) reads
exactly the request the agent was sent, rebuilt from the run record by
the same code the agents use. Code splits the agent's reasoning,
explanation and red flags into numbered statements, and the judge
(`openai/gpt-oss-20b` at low reasoning effort, `faithfulness_judge.v1`) gives each one a verdict:

| Verdict | Meaning |
|---|---|
| supported | every fact in it is in the input, or follows from it (arithmetic, rounding, 0.1822 = 18.22%, a threshold the input gives) |
| unsupported | it asserts something the input does not contain, even if true in the world |
| contradicted | the input says otherwise |

The judge must quote the input. A "supported" or "contradicted" whose
quote is not in the input word for word becomes "unsupported"; a
statement it does not answer is "unjudged", never supported.

```sh
make eval-replay CASES="case-001 case-006"   # the runs to judge
make eval-judge                              # writes <run>/faithfulness/<case>.json
make eval-metrics                            # reports faithfulness with the rest
```

The judge's model allows about 55 judgments a day on the free tier, and a
case is 5. When it runs out, `eval-judge` stops with exit status 75: run
it again later. Finished cases are skipped and every answer is cached, so
nothing is paid for twice. A judgment that no longer matches its run (a
changed output, a new judge) is not counted and is judged again.

### Validating the judge

The judge's numbers are not trusted until they are compared with a
person's labels:

1. `make judge-sheet` draws 30 agent outputs (6 per agent, from different
   cases, spread over APPROVE, REVIEW and REJECT) from the replayed runs
   and writes `backend/tests/eval/faithfulness/`: `sheet.md` (each
   output's input and numbered statements, and how to label) and a blank
   `labels.csv`. It shows no judge verdicts. It refuses to replace a
   sheet that already has labels unless `FORCE=1`.
2. A person writes `supported`, `unsupported` or `contradicted` in the
   `label` column of `labels.csv` for every statement, from `sheet.md`
   alone, and commits it.
3. `make judge-agreement LABELLED_BY=person` asks the judge about the
   same 30 outputs and reports how often it agrees with the labels:
   Cohen's kappa on "supported or not", with a 95% interval from
   resampling whole outputs; the three-way kappa and confusion matrix;
   precision and recall per label; how many of the flagged statements the
   judge caught; and every statement where the two disagree. With every
   statement labelled it writes `validation.json`.

   `LABELLED_BY` is required and says who wrote the labels. Labels written
   by a model (`LABELLED_BY=model`) are reported the same way, but they
   measure how two models agree, so they never validate the judge: only a
   person's labels do.

The judge counts as validated when a person labelled every statement, kappa
is at least 0.60, the person flagged at least 5 statements, and the
judge caught at least 80% of them. A validation holds only for the judge
and examples it was measured on: a new judge model, prompt or statement
method, or a new sheet, needs a new one. Until then `eval-metrics` says
"not validated" next to the numbers, and the faithfulness gate is not
measured.

## The CI gate

`.github/workflows/eval.yml` runs two jobs. The design is in ADR 0034.

**On every pull request** (the check is called *eval smoke set*): when
the change touches `backend/app/`, `backend/tests/eval/`, the backend's
dependencies or the workflow, CI replays the 20 cases of
`backend/tests/eval/smoke.json`. It replays them twice, with this change
and with its base commit, through the production pipeline. Every model
answer comes from the committed response cache. It posts the metric diff
as one comment on the pull request, updated on each push, and in the job
summary, and fails on any gate above. A smoke case that cannot be
replayed from the committed cache also fails it, and so does one
decided without every agent's analysis. No model is called and
no secret is used, so a pull request from a fork gets the same check.
Only the comment is missing there, because a fork's token cannot post
one.

The thresholds, in one place:

| Gate | Fails when | Measured on |
|---|---|---|
| False APPROVE | any run recommends APPROVE for a REVIEW or REJECT case | every smoke case the change replayed |
| OFAC recall | a sanctioned vendor is screened `clear` (below 100%) | every smoke case the change replayed |
| Accuracy | more than 3 points below the base commit | the cases both replayed |
| Faithfulness | more than 3 points below the base, once the judge is validated | the cases both replayed |
| Completeness | a smoke case has no committed answer for some model call | the smoke set |
| Every analysis | a smoke case was decided without one of the five agent analyses (the model's limit ran out mid-case) | every smoke case the change replayed |

On 20 cases, one case is 5 points: a single case decided worse than on
the base fails the accuracy gate.

**The RAG gate** (ADR 0043). When the change also touches retrieval, the
same check runs `make eval-rag` twice: with this change, and with its base
commit (the base's own code, knowledge base and labelled set, in a
temporary worktree). The deltas go under the smoke set's report in the
same comment. It touches retrieval when it changes:
- `rag_service.py`, `knowledge_base.py`, `vector_store.py` or
  `embeddings.py` in `backend/app/services/`, `backend/app/db/vectors.py`,
  or `backend/app/orchestrator/sources.py`;
- the labelled retrieval set or the scripts that run it
  (`retrieval*.py`, `rag_metrics.py`, `ragas_eval.py`, `rag_gate.py`,
  `smoke.py` in `backend/tests/eval/`);
- the backend's dependencies (the embedding model's runtime comes from
  them) or the workflow.

| Gate | Fails when | Measured on |
|---|---|---|
| Context recall | more than 5 points below the base, in either collection | the labelled queries both sides ask, scored with this change's labels |
| Cross-tenant | any tenant query returns a past evaluation it must not see, or cannot run | this change (absolute: the base does not matter) |
| Retrieval | a retrieval query fails | this change |

Both sides are scored with this change's labels, from each side's own
ranking. So a delta is the change in the code or the knowledge base. A
relabel does not move it, and neither does a query the base does not ask:
that one counts in the absolute numbers only, marked "new". P@1, R@3,
hit@3, MRR and the recorded contexts are shown as deltas, not gated.

RAGAS is also shown and never gated. It is measured on the contexts the
cases were recorded with, so a retrieval change does not move it.

A change that alters what an agent retrieves also changes what that agent
is asked. Its smoke cases then miss the cache, and the smoke set fails
until `make eval-smoke` records them. To see the RAG gate's report before
pushing, run `make eval-rag-gate` (about a minute). It writes
`backend/tests/eval/runs/rag-gate.md`.

**When your change fails because the cache has no answer.** You changed
what the model is asked: a prompt, an agent's input or a snapshot. Run:

```sh
make eval-smoke     # asks the model for what is missing; prints the diff against main
git add <the files it lists under backend/tests/eval/llm_cache/>
```

Paste the report it prints (also saved as
`backend/tests/eval/runs/smoke-report.md`) in the pull request, as
CLAUDE.md requires for a prompt change. It uses the primary model only.
When the day's free requests run out it exits 75: run it again later and
it continues where it stopped. A change to one agent's prompt needs about
40 requests; a change every agent sees needs up to 200, which is two
days of the free tier.

Do not ask the model again (`CACHE=refresh`) until a gate passes. The
numbers are one answer per changed request, and asking until they look
good defeats the gate. If a flipped case looks like noise, say so in the
pull request.

**Every night** (05:23 UTC, or by hand from the Actions tab), CI replays
every recorded case on `main` and reports the cases the cache cannot
answer, without failing on them. It keeps the report, the metrics
(`eval-metrics.json`) and every run record as the artifact
`eval-nightly-<run id>` for 90 days. To chart the trend, download them
(`gh run download --name eval-nightly-<id>`) and read
`head.decisions.accuracy`, `head.ofac.recall` and the other metrics from
each night's JSON.

The nightly run is replay-only unless the repository variable
`EVAL_NIGHTLY_LIVE` is `true` and the secret `GROQ_API_KEY` is set. Then
it also asks the model for the missing answers, as far as the day's free
requests go, and keeps them in a GitHub Actions cache for later nights.
That spends the same free-tier quota the app uses, so use a key from a
separate Groq account. The pull request gate never reads that cache.

## Prompt regression tests

`backend/tests/promptfoo/` holds one promptfoo test per prompt rule
(ADR 0035). For example, "the financial agent flags D/E above 3" or "an
OFAC match scores 0". Each test gives one agent a small made-up input
and checks its score, confidence and red flags. The agent runs through
the production code with its prompts from `backend/app/prompts/`, so
what is tested is what the pipeline sends.

| File | What it is |
|---|---|
| `promptfooconfig.yaml` | The tests: agent, vendor, input data and checks; each description names the rule it guards |
| `asserts.js` | The checks: `score`, `confidence` (`min`, `max`, `below`), `flagged` and `notFlagged` (a red flag matches `pattern`), `noAbsenceFlags` (no red flag that only says data is missing) |
| `provider.py` | Runs the named agent through the response cache in `llm_cache/` |
| `report.py` | The verdict and the Markdown report; promptfoo's own exit code is not the verdict |

**On every pull request** that touches `backend/app/`, the prompt tests,
the backend's dependencies or the workflow, the CI check *prompt
regression tests* replays every test from the committed answers. It
calls no model, posts the results as a PR comment, and fails when a
check fails, a test has no committed answer, or a test did not run.

**When you change a prompt:** run `make eval-prompts-record`. It asks
the main model (`gpt-oss-120b`, fallback off) for the answers the cache
lacks, prints the results and lists the new cache files to commit. A
test whose check now fails shows the agent's own words in the report.
Then decide:

- the agent is wrong: fix the prompt;
- the agent is right and words its flag differently: widen the test's
  `pattern`;
- the test is wrong (its input does not show what its description
  claims): fix the input, never the bar.

Don't record again until the test passes. When the day's requests run
out, the remaining tests are *not tried* and the command exits 75: run it
again later. A test that waits on the model's limits for more than 5
minutes errors with "Python worker timed out": it recorded nothing, so
run it again.

First recording (2026-12-29, over nine attempts on the free tier): 17 of 17
pass, 34 answers committed, and `make eval-prompts` replays them with no
model, the same on two runs. One test was wrong at first. "A vendor
meeting the priorities raises no dealbreaker" gave evidence for only one
of the client's three priorities, and the agent scored it 52 against a
bar of 60, naming the two that had no evidence. With US data residency
and 24/7 support added to the input, it scores 66.

**Adding a test:** copy one in `promptfooconfig.yaml`, change the input
so that exactly one prompt rule decides it, and check the rule's outcome.
Use a fictional vendor unless the test is about a real name. Run
`make eval-prompts-record` and commit the new files in
`backend/tests/promptfoo/llm_cache/`. `make eval-prompts` must then pass
with no key.

## Retrieval traces

Phase 2b measures the RAG context, so each agent's retrieval is recorded
in detail (ADR 0036). `make eval-retrieval` (`CASES=...`, default every
recorded case) needs no model and no key. It writes
`backend/tests/eval/runs/<UTC time>/retrieval.json`:

| Part | What it holds |
| --- | --- |
| `summary` | cases and calls; how many contexts are reproduced; failed queries; for each agent, how often each chunk reached the prompt; cases with no snapshot |
| `cases.<case>[]` | one trace per agent: `agent`, `industry`, `context` (the block the prompt got), `reproduced`, and `queries` |
| `queries[]` | `collection`, `text`, `where`, `hits` (every chunk ranked, nearest first, with its cosine distance), `used` (the ids whose text reached the prompt), `note`, `error` |

The agents still get the context the snapshot recorded: their cached
answers depend on it. The trace runs the production retrieval
(`app/services/knowledge_base.py`) again, on a throwaway store seeded
with the production texts, and `reproduced` says whether it gives the
same text. A test fails when a committed snapshot is not reproduced, so
an edit to the knowledge base cannot leave the evals measuring the old
retrieval. Such an edit means recording the affected cases again.

`make eval-replay CASES=... RETRIEVAL=1` adds the same traces to each
run file, next to the agents' answers.

The first capture (93 cases, 465 agent calls, all reproduced) shows:

- The Healthcare benchmark never reaches a prompt. "Healthcare" cases get
  the Manufacturing benchmark (32 of 40 calls) or the IT one.
- Only one compliance text reaches a prompt: the universal one (the OFAC
  rule) in 45 of 93 calls, the industry one in the rest.
- Software vendors' operational and strategic agents get the
  Manufacturing benchmark in 16 of 40 calls each.

### Retrieval test set

`backend/tests/eval/retrieval_set.json` labels what retrieval should
return (ADR 0037). It labels 48 industries, not query strings. `make
eval-retrieval-set` asks each one through the production retrieval: once
per agent for the benchmarks (240 queries), and once per agent that gets
compliance requirements (144). The labels follow these rules:

| Collection | The right chunks |
| --- | --- |
| benchmarks | the one benchmark whose industry this is; none for telecommunications, government, retail, energy and other industries no benchmark covers |
| compliance | `comp_universal` for every industry, plus `comp_it_services` for IT, software and cybersecurity, or `comp_manufacturing` for manufacturing |

Industries are grouped, and each group gives the reason for its labels.
Each name is canonical (a name the app produces), a variant (another name
for the same industry), a trap ("Drug Manufacturers - General" is
healthcare), or none. Every industry a recorded case asks about is in the
set. The labels judge retrieval for the industry name it was given, not
whether the scraper picked the right industry.

Seven tenant queries run on a store of past evaluations of two
organisations. Each lists the evaluations that may reach the prompt: its
own org's, never the vendor's own. The command exits 1 if any query
returns another org's evaluation. The quality numbers are a baseline for
now:

| Group | Benchmark right | Compliance rules reached |
| --- | --- | --- |
| financial_services | 20/35 (57%) | 86% |
| healthcare | 0/35 (0%) | 71% |
| it | 39/50 (78%) | 50% |
| logistics | 18/25 (72%) | 20% |
| manufacturing | 40/40 (100%) | 44% |
| no_benchmark | 55/55 get a wrong benchmark | 82% |
| **all** | 117/185 (63%) | 61% |

To add an industry, put it in the group whose labels fit it, with a
`why` when that is not obvious. A new group needs a `why`, and its
compliance labels must include `comp_universal`. The loader refuses
unknown chunk ids and an industry listed twice.

### RAG metrics

`backend/tests/eval/rag_metrics.py` (ADR 0038). RAGAS is in the `eval`
dependency group: `uv sync` installs it, and the Docker image and the
runtime audit never do. Its usage analytics are switched off before it is
imported.

**Retrieval** (`make eval-retrieval-metrics`) scores the production
ranking of every labelled query at k = 1, 3 and 5:

| Metric | Meaning |
| --- | --- |
| precision@k | the share of the top k that are labelled right (RAGAS's ID-based context precision) |
| recall@k | the share of the labelled chunks that are in the top k (RAGAS's ID-based context recall) |
| hit@k | 1 when any labelled chunk is in the top k |
| MRR | 1 / the rank of the first labelled chunk |

Only the top chunk reaches a prompt today, so k = 1 is what the agents
get:

| | P@1 | R@1 | R@3 | hit@1 | MRR |
| --- | --- | --- | --- | --- | --- |
| Benchmarks | 0.63 | 0.63 | 0.83 | 0.63 | 0.76 |
| Compliance requirements | 0.79 | 0.61 | 1.00 | 0.79 | 0.90 |

Healthcare scores 0.00 at k = 1. Queries labelled "none" have no recall;
something came back for all 55 of them.

**Generation** (`make eval-rag-judge RUN=...`, `CACHE=only` for no model
calls) scores each agent of a replay run with RAGAS's Faithfulness and
AnswerRelevancy. The answer is the agent's reasoning and explanation, and
the context is its exact analysis request, the same input the Phase 2
judge reads.

The judge (ADR 0039) is `openai/gpt-oss-20b` at low effort, as the Phase 2
judge: free, and not the agents' model. It goes through the eval response
cache, so a sample is judged once and replayed after that. The embeddings
are the local MiniLM model. RAGAS generates one relevancy question per
answer (its default is three), so each agent answer costs 3 judge
requests and about 5,700 tokens: about 7 cases a day on the free tier. A
used-up day stops the run (exit 75) with what was judged kept. First run,
two smoke cases (006 and 033), not validated (see "Validating RAGAS
faithfulness" below):

| Agent | Faithfulness | Answer relevancy |
| --- | --- | --- |
| compliance | 0.69 | 0.65 |
| financial | 0.54 | 0.70 |
| operational | 0.72 | 0.83 |
| reputation | 0.56 | 0.68 |
| strategic | 0.53 | 0.62 |
| **all** | **0.61** | **0.70** |

`make eval-replay ALL=1 PRUNE=1` deletes every cache entry the replay did
not use, the judges' answers included: prune only when you mean to.

**Noise sensitivity** (`make eval-rag-noise CASES=...`) replays each case
as recorded and again with one irrelevant chunk in every agent's
knowledge-base block: the benchmark ranked last for that agent, under the
vendor's header. The scores should not move. It reports each agent's
change, how many moved more than 5 points, and any decision that changed.
The first run of a case costs about 10 requests of the agents' model;
the answers are cached.

### Validating RAGAS faithfulness

`make ragas-agreement LABELLED_BY=person|model` (ADR 0040; `CACHE=only`
for no model calls) checks RAGAS faithfulness against the 30 labelled
examples of "Validating the judge" and against the Phase 2 judge, which
it reads from the cache and never calls:

- **Statement level.** RAGAS's verdict step, with its own prompt, judges
  exactly the 272 labelled statements. RAGAS says only yes or no, so the
  comparison is on "supported or not". The numbers come from the Phase 2
  judge's own agreement code.
- **Output level.** RAGAS's whole score of each example, statement
  splitting included, against the share of its statements the labels
  call supported: Spearman and the mean absolute difference.

RAGAS faithfulness is trusted only when all of these hold:
- a person labelled every statement;
- statement kappa ≥ 0.60;
- the labels flag at least 5 statements, and RAGAS catches ≥ 80% of them;
- output-level Spearman ≥ 0.60;
- no call failed, and nothing is pending.

Answer relevancy has no labels: it is never trusted.

The statement verdicts take 30 judge requests and the whole scores 60.
`gpt-oss-20b` allows 100 requests a day, so the scores can be left
pending: the report says so, the command exits 75, and the next run
continues from the cache.

First run, 2026-12-29, on the current labels. **These labels were written
by a model, so the run validates nothing**: it shows only how two models
agree.

| Against the model's labels | RAGAS | Phase 2 judge |
| --- | --- | --- |
| Statements judged | 272 of 272 | 272 of 272 |
| Agreement | 73% | 64% |
| Kappa (95% interval) | 0.21 (0.09 to 0.32) | 0.17 (0.05 to 0.29) |
| Flagged statements caught (of 49) | 22 (45%) | 30 (61%) |
| Precision of its flags | 32% (of 68) | 27% (of 110) |

RAGAS and the Phase 2 judge agree on 62% of the statements (kappa 0.17).
Neither comes near the bar against these labels, and the two judges do
not agree with each other either. On this evidence no faithfulness
number, RAGAS's or the Phase 2 judge's, is trusted: both are reported as
"not validated". The output level is pending (the day's requests ran out
after the statement verdicts). A person's labels on the same sheet settle
both judges at once:

```bash
make judge-agreement LABELLED_BY=person
make ragas-agreement LABELLED_BY=person
```

### The RAG evaluation

`make eval-rag` (ADR 0042) is the one report on retrieval. It needs no
model, no key and no network, and two runs on the same code write
byte-identical JSON (`runs/<time>/rag.json`, and `rag.md`):

| Part | What it says | From |
| --- | --- | --- |
| Retrieval | Context recall (recall@1: the right chunks that reach the prompt), P@1, R@3, hit@3, MRR, per collection | the labelled retrieval set |
| Tenancy | **Cross-tenant results**: past evaluations a query must not see that came back. Must be 0 | the set's tenant queries |
| Recorded contexts | How many agents of every recorded case get the context they were recorded with | the snapshots |
| Generation | RAGAS faithfulness and answer relevancy, **not validated** (ADR 0040): reported, never gated | the judge's cached answers |

It exits 1 when a tenant query leaks or a retrieval query fails. A
recorded context that no longer reproduces is reported, not failed: the
change alters what those agents are asked, so `make eval-smoke` must
record them again. On a pull request, the RAG gate compares it with
`main` (see "The CI gate").

First run (2026-12-30):

| Collection | Context recall | P@1 | R@3 | MRR |
| --- | --- | --- | --- | --- |
| Benchmarks | 0.63 | 0.63 | 0.83 | 0.76 |
| Compliance requirements | 0.61 | 0.79 | 1.00 | 0.90 |

Cross-tenant results 0 (7 of 7 tenant queries as allowed). 465 of 465
recorded agent contexts reproduce. RAGAS on cases 006 and 033:
faithfulness 0.61, answer relevancy 0.70 (not validated).

This replaces the Phase 0 scaffold: the old `ragas_eval.py` scored
made-up "demo" answers, and `run_eval.py` read live results from the
production database. Both are deleted.

### Does RAG help? (ablation)

`make eval-rag-ablation` (ADR 0041; `CACHE=only` for no model) replays
ten golden cases with each agent's knowledge-base block changed:

| Setting | What each agent gets |
| --- | --- |
| `k1` | production: the nearest benchmark (and compliance text), as recorded |
| `off` | no knowledge-base block |
| `k3`, `k5` | the nearest 3 or 5 of each collection (there are 5 benchmarks and 3 compliance texts) |
| `off:<agent>`, `k3:<agent>`, `k5:<agent>` | one agent changed, the others at k1 |

Only `off`, `k3` and `k5` ask the model, about 10 requests per case. The
one-agent settings replay those answers through the real pipeline at no
cost, because no agent sees another's context. The ten cases, fixed
before the first run, cover every industry group and decision: 006, 013,
015 (APPROVE); 033, 046, 052 (REJECT); 002, 066, 100, 029 (REVIEW).
k1 and off are asked three times on 002, 046 and 066 for the composite's
spread.

Each agent gets the setting with the fewest false APPROVEs, then the most
correct decisions, then the most composites in range. Ties go to fewer
chunks, so retrieval that does not measurably help is turned off. The
answers live in `backend/tests/eval/ablation/`, apart from the main
cache: pruning the main cache never deletes them.

## Still to come (Phase 2)

- Item 4: a second person labels 20 cases blind, to measure agreement
  (`make label-packet`); until then the labels are drafts.
