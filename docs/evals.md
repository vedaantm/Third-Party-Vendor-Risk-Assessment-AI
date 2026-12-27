# Evals

How VendorIQ is measured: what each number means, how to produce it, and
the thresholds a change must meet. Design: ADR 0022 (replay), ADR 0026
(response cache), ADR 0027 (metrics).

## Running

```sh
make eval-check                              # every snapshot replays cleanly (no network, no model)
make eval-replay CASES="case-001 case-004"   # replay through the agents; answers cached
make eval-replay ALL=1 CACHE=only            # every case from the cache: no key, no quota, ~1 s a case
make eval-metrics                            # score the newest run
make eval-metrics RUN=backend/tests/eval/runs/<head> BASE=backend/tests/eval/runs/<base>
```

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

To review a case: open each `label_basis` source, check that it still
says what the line says, apply the rubric, then set `label_status` to
`reviewed`. If the label is wrong, fix the label and its basis in the
same change and note why in the PR.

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

`eval-metrics` fails when:

| Gate | Threshold |
|---|---|
| False APPROVE | 0 runs |
| OFAC recall | 100%, when the runs include a sanctioned vendor |
| Accuracy against the base (with `BASE`) | no more than 3 points lower |

A gate that cannot be measured is listed as **not measured** under the
table: a passing gate there means "not tested". Version 2.0 of the
dataset has 28 REJECT cases, 14 of them sanctioned vendors, so both gates
are measured once those cases are recorded.

## Still to come (Phase 2)

- Item 4: second-labeller agreement (Cohen's kappa).
- Item 6: faithfulness judge.
- Item 9: the smoke set, the PR comment and the nightly run. `make
  eval-smoke` fails until then, so prompt changes stay blocked as
  CLAUDE.md requires.
