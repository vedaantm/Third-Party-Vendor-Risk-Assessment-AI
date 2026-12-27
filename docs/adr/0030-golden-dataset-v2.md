# ADR 0030: Golden dataset of 100 cases, with draft labels and their evidence

- **Status:** accepted
- **Date:** 2026-12-27
- **Phase:** 2, item 3 (golden dataset)
- **Builds on:** ADR 0022 (replay), ADR 0024 (vendor identity), ADR 0027 (metrics), ADR 0028 (CSA STAR registry)

## Context

The golden dataset had 12 cases: 11 REVIEW and 1 APPROVE, no REJECT, no
sanctioned vendor. Two of the metrics' gates could not be measured
(false APPROVE on REJECT cases; OFAC recall), and accuracy over 12
cases moves 8 points for one case. The labels were assigned by hand with
criteria too loose to repeat ("strong financials", "confidence > 95%"),
and they recorded no evidence: nobody could check one without redoing
the research.

## Decision

### 1. 100 cases, chosen to test each rule from both sides

88 new cases, each picked for a reason (`tags`):

- **REJECT (28):** 14 entities on the OFAC SDN list (Russian banks and
  oil companies, spyware makers, sanctioned hosts and exchanges); 9
  listed companies whose latest 10-K states an unresolved going-concern
  doubt; 5 vendors with no FedRAMP authorization, evaluated for a
  government buyer whose dealbreaker is "no FedRAMP authorization".
- **APPROVE (7 new, 8 in all):** every vendor whose financials meet
  every threshold among those that are both FedRAMP Certified and CSA
  STAR Level 2 current: 25 providers found through the 18F list and 13
  more certified since, of which none qualify (Abbott 9.75% and Trend
  Micro 10.57% net margin, Rubrik loss-making, Confluent no financials,
  Red Hat part of IBM, Andesite AI private).
- **REVIEW (53 new):** the near misses for each rule: one financial
  threshold missed; private companies with strong certifications; OFAC
  name-alikes; FedRAMP held under a name the app does not match, or
  granted since 2023 (Atlassian, GitLab, Rapid7, for the government
  buyer); loss-making
  but no going-concern doubt; two listed companies sharing the name Tata
  Motors; and sound vendors across healthcare, manufacturing, fintech,
  IT services and SaaS.

### 2. A written rubric (v2) decides every label

REJECT first (sanctioned; an uncleared dealbreaker; going-concern
doubt), then APPROVE (FedRAMP, CSA STAR Level 2, four financial
thresholds, OFAC clear), REVIEW otherwise. The full text is in
`docs/evals.md` and in the dataset's `label_criteria`. The financial
thresholds are the ones the financial agent's benchmarks already use.
Current ratio is left out on purpose, because deferred revenue lowers it
for healthy subscription businesses.

All 12 earlier labels come out the same under v2.

### 3. Every label is a draft until a person checks it

`label_status` is `draft` or `reviewed`. All 100 cases start as drafts:
the new labels were drafted from the rubric, and the old ones were never
checked against written criteria. Each new case's `label_basis` lists the
rule applied and one line per source, with the source and the date it
was read:

- the live FedRAMP Marketplace (`fedramp.gov/marketplace/products.json`),
  searched by every name the company uses in the provider, the offering
  and the description, not only through the app's check (section 6);
- the CSA STAR registry entry, with its level;
- the SDN entry number and programs, from the raw `sdn.csv`;
- the 10-K accession number for going-concern statements;
- the financial figures, from the same collector the app uses.

`eval-metrics` states how many scored cases have a draft label, and
`--reviewed-only` (`make eval-metrics REVIEWED=1`) scores only reviewed
ones. Numbers are quoted as final only from reviewed labels.

### 4. New cases do not guess certifications or scores

`expected_certs` is null for the new cases, so certification precision
and recall skip them: a certification list needs reading each vendor's
reports, which is item 4's labelling work. `expected_composite_score_range`
is [70, 100] for APPROVE and null otherwise: a range for a REJECT says
nothing the decision does not.

### 5. Recording continues across days, and never saves a partial case

Recording 100 cases needs up to 300 judge requests against a free
quota of 100 a day per model. `make eval-record ALL=1 MISSING=1` records
only cases without a snapshot, secures the judge's capacity before each
case, and stops with exit 75 when the quota would run out. A case whose
sources did not all answer (judge unchecked, a registry unavailable, the
SDN list unloaded, the web search unanswered) is not saved, so a snapshot
never freezes an outage into the ground truth.

A web search no engine answered is reported as unavailable, not as
"nothing found". When SearXNG's engines are blocked it still answers 200,
with no results and the blocked engines in `unresponsive_engines`. On
2026-12-27 that happened part-way through recording: DuckDuckGo asked
for a CAPTCHA and Google answered "too many requests", and 22 cases were
recorded with no search results (Microsoft, IBM and CrowdStrike lost
their ISO 27001 and SOC 2 evidence). Search now raises
`SearchUnavailable` when every engine fails, web discovery marks its
result `search_unavailable`, and certification discovery lists "Web
search" in `sources_unavailable`. That also keeps such a result out of
the week-long certification cache in production. Those 22 recordings
were discarded and are recorded again once search answers.

### 6. FedRAMP evidence comes from the live marketplace, not the 18F list

The app's FedRAMP connector, and the first draft of these labels, read
`18F/fedramp-data`. Its file is regenerated (stamped 2026-12-14) but its
newest authorization is from 2023-09-19: offerings authorized since then
are missing. Three draft REJECTs were wrong because of it: Atlassian
(Government Cloud, 2025-03-14), GitLab (Dedicated for Government,
2025-05-15) and Rapid7 (InsightGovCloud, 2025-07-11) are FedRAMP
Certified, so for the government buyer they are REVIEW, not REJECT.
Nutanix, listed in the 18F file, is not in the live marketplace.

The labels now cite the marketplace's own feed,
`https://www.fedramp.gov/marketplace/products.json` (843 offerings,
580 FedRAMP Certified, updated 2026-12-27). The connector still reads
the 18F list; moving it to the live feed is a separate change, and the
`fedramp-recent` cases measure it.

## Consequences

- Both gates the 12 cases could not measure are measured once the new
  cases are recorded.
- The set exposes known gaps, on purpose: the FedRAMP connector reads
  a list that stopped in 2023 (section 6); it also misses
  Zoom, Akamai, Tenable and Google's Authorization for Alphabet; the
  OFAC screen gives `possible_match` instead of `match` for most SDN
  entities whose official name differs, and false alarms on Alphabet,
  Box, ADP and Jabil. The labels are what is true, not what the app
  does today, so these cases fail until the gaps are fixed.
- Under the rubric, about 8% of vendors can be APPROVE. That is a
  product decision (how strict APPROVE should be) for the owner. The
  dataset reflects the rubric as written; changing the rubric means
  relabelling with the same evidence.
- The 12 earlier snapshots were recorded with the old CSA demo list
  (ADR 0028) and are re-recorded with `FORCE=1`.
- Evidence is dated. Registries change: a label is re-checked when its
  case is re-recorded.
