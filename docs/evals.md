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
table. With the current 12 cases that is:

- **False APPROVE on REJECT cases.** No case is labelled REJECT.
- **OFAC recall.** No case is a sanctioned vendor.

Phase 2 item 3 (100 cases, including SDN entities and REJECT cases)
closes both gaps. Until then a passing gate there means "not tested", and
the report says so.

## Still to come (Phase 2)

- Item 3: golden dataset from 12 to 100 cases.
- Item 4: second-labeller agreement (Cohen's kappa).
- Item 6: faithfulness judge.
- Item 9: the smoke set, the PR comment and the nightly run. `make
  eval-smoke` fails until then, so prompt changes stay blocked as
  CLAUDE.md requires.
