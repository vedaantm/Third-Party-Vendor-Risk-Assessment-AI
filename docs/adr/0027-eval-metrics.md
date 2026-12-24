# ADR 0027: Eval metrics that never report an untested gate as passed

- **Status:** accepted
- **Date:** 2026-12-24
- **Phase:** 2, item 5
- **Builds on:** ADR 0022 (eval replay), ADR 0026 (response cache)

## Context

Replay (ADR 0022) and the response cache (ADR 0026) give repeatable runs,
but nothing yet turned a run into numbers. Without numbers we cannot say
whether a change helped, and the CI gate (item 9) has nothing to compare.

The dataset shapes what can honestly be claimed. Today's 12 cases are 11
REVIEW and 1 APPROVE: no REJECT case and no sanctioned vendor. A naive
metric would report "false APPROVE 0%" and "OFAC recall 100%" over zero
cases. Those are the two numbers a reader trusts most, and they would
mean nothing.

## Decision

`backend/tests/eval/metrics.py`, run with `make eval-metrics`, scores the
records that `harness.py replay` writes. The definitions and thresholds
are in `docs/evals.md`. The choices that matter:

1. **"Not measured" is a result.** Every metric reports the number of runs
   it is over, and a metric with no eligible run is `None`, printed as
   "not measured". The gates return the failures and, separately, every
   gate they could not measure; the report lists the latter under the
   table. A missing REJECT case or sanctioned vendor is therefore visible
   on every run until the dataset has one.
2. **Labels come from the golden dataset as it is now,** not from the copy
   in each record. A fixed label applies to old runs too, and a base and a
   head are scored with the same labels.
3. **OFAC recall counts anything but "clear" as caught.** `possible_match`
   and `unavailable` both send the vendor to manual screening (the UI's
   rule, OfacBanner), so neither lets a sanctioned vendor through. False
   alarms (clear vendors shown as a possible match, such as the Accenture
   case) are reported separately, so a fix for false alarms cannot quietly
   cost recall.
4. **Consistency counts only runs that asked the model.** A cached answer
   (ADR 0026) is identical by construction, so its spread of 0 would say
   nothing. Each record's `model_calls` tells the two apart, and the
   report says how many cached runs it left out.
5. **Entity resolution checks attribution, not search.** Since ADR 0024
   the user picks the company and the eval fixes it per case, so this
   checks that the data came from that company: the company id, the 10-K's
   CIK, and the financial data's company name. How well the directory
   search ranks the right company needs the directory database, which
   evals don't use, so it is measured separately.
6. **The command fails the gates.** Exit 1 on any false APPROVE, on OFAC
   recall below 100% when measurable, or, with `BASE`, on accuracy more
   than 3 points below the base. Exit 2 means runs that cannot be scored
   (an empty folder, a case missing from the dataset): an error, never an
   empty score.

## Consequences

- The first real numbers (case-001, 7 runs) were:
  - Certification recall 36.7%: three of the four labelled TCS
    certifications were not found.
  - 0% of composites inside the labelled range: 69–74 against 85–95.
  - A composite spread of 3.5 points between two live runs of the same
    input.

  These are findings for item 3's relabelling and for the certification
  work, not failures of this item.
- Item 9 builds the PR comment on `render(head, base)`, and the nightly
  trend on `--json`.
- With few runs, calibration error is noisy, so it is reported with its
  run count and is not gated.
