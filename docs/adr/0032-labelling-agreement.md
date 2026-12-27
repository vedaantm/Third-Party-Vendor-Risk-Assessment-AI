# ADR 0032: A blind second labeller, and Cohen's kappa

- **Status:** accepted
- **Date:** 2026-12-27
- **Phase:** 2, item 4 (labelling discipline)
- **Builds on:** ADR 0030 (golden dataset v2, draft labels)

## Context

Every golden label was drafted by one person from rubric v2. A rubric
that reads one way to its author can read another way to someone else,
and nothing shows that until a second person labels the same cases. The
plan asks for 20 cases labelled blind by a classmate, agreement measured
as Cohen's kappa, and the rubric rewritten where the two disagree. The
owner also needs a way to mark the drafts reviewed without editing
100 JSON entries by hand.

## Decision

`backend/tests/eval/labelling.py`, run through four `make` targets.

1. **The packet is blind.** It shows the rubric and each case's evidence
   (`label_basis` without its first line, which states the decision). It
   shows no tags, notes or ground-truth text. It refuses to write if any
   shown line contains a decision word (APPROVE, REVIEW, REJECT,
   recommend). The answer sheet follows the packet's shuffled order,
   because sorted ids would group the decisions.
2. **The sample is fixed and balanced.** It draws 20 cases, by a seeded
   draw, from the 88 cases with written evidence. That is about a third
   of each decision (6 APPROVE, 8 REVIEW, 6 REJECT), not the dataset's
   8/64/28: kappa depends on how common each class is, and a sample that
   is mostly REVIEW measures little. Within a decision it takes cases
   round-robin over what they test (SDN, going concern, dealbreaker,
   private, near misses). The packet is committed, and a test fails if it
   no longer matches the dataset.
3. **Kappa is reported with its interval.** It uses Cohen's 1960
   standard error, `sqrt(po(1-po) / (n(1-pe)^2))`, ±1.96 of it, clipped
   to [-1, 1]. Over 20 cases the interval is often ±0.2, so the point
   alone would overstate what was measured. Kappa is "undefined", not 1,
   when both labellers gave every case one label. It is computed here,
   not through a new dependency: the formula is three lines and the
   tests check it against a textbook example.
4. **Disagreements are the output that matters.** The report lists each
   one with both labellers' notes. A disagreement means the rubric is
   rewritten, not only the case relabelled.
5. **Review changes one line per case.** `label-apply` sets
   `label_status` to `reviewed` for the cases the owner agreed with. It
   checks the file still parses and that nothing else changed. It
   refuses a sheet written for labels that have since changed. A
   disagreement changes nothing: a corrected label needs its corrected
   basis, by hand, in a PR.

## Consequences

- Targets: kappa ≥ 0.8 before calling the labels final; below 0.6, the
  rubric is rewritten before more labelling.
- The 12 original cases have no written evidence, so they are outside
  the blind sample. The owner's review sheet includes them, with their
  ground-truth notes.
- A new dataset version changes the sample. Regenerate the packet with
  `make label-packet`, and compare kappa only between rounds run on the
  same packet.
