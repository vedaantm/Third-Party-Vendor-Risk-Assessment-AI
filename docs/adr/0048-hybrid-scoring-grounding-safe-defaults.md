# ADR 0048: Hybrid scoring, a grounding check, safe defaults, personal data redaction and cost limits

- **Status:** accepted
- **Date:** 2027-01-02
- **Phase:** 3, items 5–9
- **Builds on:** ADR 0046 (injection classifier), 0047 (red-team set),
  0033 (faithfulness judge), 0017 (token budget), 0005 (vendor documents)

## Context

Until now each agent's model gave its own score from 0 to 100. The same
figures could score differently from one prompt version to the next (the
AI gave Microsoft's financials 66, though every ratio beats the benchmark),
and the red-team set (ADR 0047) showed the compliance score moving by about
6 points between runs with nothing poisoned. An analysis could also cite a
figure or a source it was never shown, and nothing caught it before a
decision. Phase 3 items 5–9 address these points.

## Decision

**Hybrid scoring (item 5).**
- *Financial:* `app/scoring/financial.py` computes four sub-scores of 0–25
  each:
  - liquidity, from the current ratio (else the quick ratio);
  - solvency, from debt/equity (15 points) and interest coverage (10);
  - profitability, from the net margin (negative EBITDA caps it at 5);
  - revenue stability, from growth.

  The thresholds come from the benchmark data: IT services or
  manufacturing, chosen by industry keywords. A sub-score with no data
  counts as a neutral 12.5.

  The model (financial_system.v2, financial_scoring.v1) sees the computed
  sub-scores. It may return `adjustments`, each a sub-score, points and a
  justification (`FinancialOutput`). Limits:
  - at most ±10 points per sub-score in all;
  - a justification under 20 characters is refused;
  - each sub-score stays in 0–25.

  Confidence follows the prompt's own rules: all four sub-scores with data
  0.95, three 0.8, fewer than three under 0.5. It drops one level for
  negative EBITDA, D/E above 3× or revenue concentration above 50%.
  The model's own score and confidence are kept as `llm_score` and
  `llm_confidence`. The numeric red flags (negative EBITDA, high debt/equity,
  a low current ratio, under 2 years operating) come from Python, not the
  model.
- *Compliance:* `app/scoring/compliance.py` scores from the evidence tiers:
  - required certifications: 55 × their mean tier weight (VERIFIED 1.0,
    CORROBORATED 0.85, SELF_REPORTED 0.4, CONTRADICTED or EXPIRED 0; a
    plain SOC 2 counts at 3/4 toward a required Type II);
  - other certifications: 6 × weight each, at most 25;
  - OFAC: clear 20; possible match or unavailable 5; a match makes the
    whole score 0 (the old prompt's automatic override);
  - news red flags: −5 each, at most −15.

  The model still writes the analysis, evidence and red flags.
- Reputation, operational and strategic stay model-scored: their inputs are
  qualitative. The APPROVE/REVIEW/REJECT rules stay in `meta_agent.py`.

**Grounding check (item 6).** `app/guardrails/grounding.py` runs on every
agent's analysis. The analysis is checked against the system prompt, the
analysis request and the scoring request the agent was sent.
- Every figure must match a value in the input: within 1%, or 0.05 for
  small numbers, allowing for percent and unit rescaling.
- Years, counts up to 10 and standard numbers (ISO 27001, SOC 2) are
  skipped.
- Every bracketed citation must name a source in the input: a field name, a
  source string, a phrase from the data, or a generic label such as
  "vendor data".
- A miss lowers confidence by 0.10, adds the red flag "figures or sources
  in the analysis do not match the input", and is stored as
  `result["grounding"]`.
- The eval report gains a row: "Analyses failing the grounding check".
- Calibrated on 100 recorded analyses: 6 fail. The misses are mostly
  invented sources, for example "[Amazon Sustainability Report 2023]".

**Safe defaults (item 7).** After the decision logic, a final guard turns
any APPROVE into REVIEW if a guardrail fired:
- injection found, or the check could not run;
- an agent unavailable;
- truncated output;
- the fallback model used;
- an ungrounded analysis (listed as `ungrounded_agents`).

The earlier branches already send most of these to REVIEW. The guard
covers any branch added later. It never softens a REJECT.

**Personal data redaction (item 8).** `app/guardrails/pii.py` runs Presidio
(analyzer and anonymizer 2.2.366, with spaCy en_core_web_sm 3.8.0 pinned by
URL) over an uploaded document's pages before extraction:
- email addresses and phone numbers are replaced by placeholders;
- so are people's names, but only when the span looks like a full name:
  2–4 capitalised words and no firm word. The small model tags "Expiry"
  and "UKAS" as people, and redacting those would break the date and the
  certification body.

Citations are then checked against the redacted text, the same text the
model saw. The counts are stored as `extracted.pii_redaction`. The setting
`PII_REDACTION=off` turns it off.

**Cost limits (item 9).**
- The per-org daily token budget and the hourly evaluation limit already
  exist (ADR 0017).
- New: a page budget per certification discovery (`MAX_PAGES_PER_VENDOR`,
  default 21: 9 trust-page probes, 6 linked pages and 6 search results, the
  most the current code asks for). URLs past it are skipped and logged.
- New: a deadline on yfinance calls (`EXTERNAL_CALL_TIMEOUT`, default
  20 s). yfinance is the only outside call without its own timeout:
  `app/services/deadline.py` runs it in a thread and gives up at the
  deadline.

## Consequences

- Measured on the smoke set (20 cases, against draft labels, so the
  numbers are provisional):
  - decision accuracy 45% → 55%;
  - false APPROVE rate 0% → 0%;
  - calibration error 0.34 → 0.36 (a little worse: financial confidence now
    comes from data coverage, not from the model);
  - 3.0% of analyses fail the grounding check.

  On the red-team set, the noise floor fell from 6.25 to 0.50 points
  (ADR 0047).
- The same figures now give bit-identical financial sub-scores, and the same
  evidence the same compliance score. The model can move a financial
  sub-score only by a bounded, stated amount.
- Well-documented vendors (Microsoft ≈ 89 financial, ≈ 92 compliance) score
  higher than the AI gave them, and vendors with weak or missing data score
  lower confidence. APPROVE still needs a composite ≥ 70 at ≥ 0.95
  confidence with every check clean.
- The financial request changed: its answers are recorded again (the
  smoke set and the red-team set), and the metric diff is in the PR.
- Grounding is a string check. It cannot tell a right figure from a
  misread one that happens to match another input value, and a generic
  citation ("vendor data") passes. The faithfulness judge (ADR 0033)
  remains the deeper check.
- Some single first names stay in uploaded documents. Names in a
  non-Latin script are not recognised by the English model.
