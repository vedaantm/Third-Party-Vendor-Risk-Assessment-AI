# ADR 0037: The retrieval test set

- **Status:** accepted
- **Date:** 2026-12-29
- **Phase:** 2b, item 2 (retrieval test set)
- **Builds on:** ADR 0010 (tenant-scoped RAG), ADR 0036 (retrieval traces)

## Context

Item 1 records what retrieval returns. To score it, each query needs a
label: the chunks that should come back. The plan asks for 40+ queries
over `industry_benchmarks` and `compliance_requirements`, covering
industries with no benchmark, near-duplicate industries, and
past-evaluation queries that must not cross tenants.

Three facts shaped the set.

- **The query is built from the industry and the agent.** `retrieve()`
  asks `"<industry> <agent> financial benchmarks scores averages"` and
  `"<industry> compliance requirements certifications"`. A test query
  must go through that same code, or it measures a query production
  never sends.
- **Every seed text is about one industry.** Whether a chunk is right
  depends on the vendor's industry, not on which agent asks.
- **Industry names arrive in many forms.** The scraper maps yfinance's
  names onto nine standard names (`_YFINANCE_INDUSTRY_MAP`). Names it
  does not map pass through unchanged: the recorded cases include
  "Software - Infrastructure", "Auto Manufacturers" and "Diagnostics &
  Research".

## Decision

1. **Label industries, not query strings.** `tests/eval/retrieval_set.json`
   lists 48 industries in six groups. Every industry in a group inherits
   the group's labels and the reason for them, so two names for the same
   industry cannot be labelled differently by mistake. The runner asks
   each industry once per agent for the benchmarks (240 queries) and once
   per agent that gets compliance requirements (144 queries), through the
   production `retrieve()`.

2. **The labelling rules** (in the file, and in `docs/evals.md`):
   - Benchmark: the one benchmark whose industry this belongs to, or none.
     When none applies (telecommunications, government, retail, energy,
     an unknown industry), any benchmark in the prompt is the wrong
     industry's numbers.
   - Compliance: `comp_universal` (the OFAC rule, GDPR and CCPA are not
     certifications) applies to every industry. `comp_it_services` also
     applies to IT, software and cybersecurity, and `comp_manufacturing`
     to manufacturing.
   - Each name has a kind: canonical (a name the app produces), variant
     (another name for the same industry), trap (a name that shares words
     with another industry, such as "Drug Manufacturers - General", which
     is healthcare), or none.
   - Every industry any recorded case asks about is in the set (tested).

3. **Labels judge retrieval, not the industry classifier.** A vendor with
   the wrong industry (Boomi, integration software, is recorded as
   "Healthcare") is a scraper problem. The set asks what the right chunk
   is for the industry name the retrieval was given.

4. **Tenant queries carry explicit labels.** A second store holds six past
   evaluations of two organisations, written with
   `knowledge_base.evaluation_entry`, which `rag_service.store_evaluation`
   now uses too, so the format is the production one (tested). There are
   seven queries, including:
   - an org with no evaluations;
   - a vendor that both orgs evaluated;
   - the vendor's own name in other case and spacing;
   - an industry only the other org has evaluated.

   Each lists the evaluations that may reach the prompt. A query fails
   when it returns any other org's evaluation, even one that does not
   reach the prompt, or when a disallowed one reaches the prompt.

5. **The set checks itself.** `load()` refuses:
   - unknown chunk ids;
   - a group without `comp_universal`;
   - an industry in two groups (ignoring case and spaces);
   - "none" with a benchmark, or a benchmark with no industry;
   - an allowed evaluation that is another org's or the vendor's own;
   - fewer than 40 industries.

   It names the entry in each case.

6. **A baseline, and one hard rule.** `make eval-retrieval-set` writes
   `runs/<time>/retrieval_set.json`: every query with its ranking,
   distances, the chunks that reached the prompt and the label. It also
   writes a report. It exits 1 on any tenant failure or failed query. The
   quality numbers are not gated yet. Item 3 scores the full rankings, and
   item 8 sets the thresholds.

## Consequences

The first run (only the nearest chunk reaches a prompt):

| Group | Benchmark right | Compliance rules reached |
| --- | --- | --- |
| financial_services | 20/35 (57%) | 86% |
| healthcare | 0/35 (0%) | 71% |
| it | 39/50 (78%) | 50% |
| logistics | 18/25 (72%) | 20% |
| manufacturing | 40/40 (100%) | 44% |
| no_benchmark | 55/55 get a wrong benchmark | 82% |
| **all** | 117/185 (63%) | 61% |

Tenancy: 7 of 7 queries return only what they may.

- **Healthcare is never retrieved, not even for "Healthcare".** Its text is
  mostly about HIPAA and has no line of financial figures, while every
  benchmark query contains "financial benchmarks scores averages".
- **An industry with no benchmark always gets one.** Retrieval has no
  distance cut-off.
- **One compliance text per prompt reaches at most half the rules** for
  IT and manufacturing vendors.
- **Stored past evaluations do not include the vendor's industry.** The
  past-evaluations query asks for "<industry> <agent> risk evaluation",
  so a similar-industry match can only happen by accident. The set passes
  each evaluation's industry in its result, ready for when the document
  includes it.
- **The scraper's map misses "Software - Infrastructure"**, the form in
  24 recorded cases. It lists "software infrastructure" without the dash.

None of these is changed here: items 3 and 6 measure them, and fixing
them changes every agent's prompt, which needs the eval diff.

## Alternatives considered

- **Hand-written query strings.** They would not be what production
  sends; the query builder is part of what is measured.
- **One label per (industry, agent).** The texts do not depend on the
  agent, so this would repeat each label five times and invite mistakes.
- **Derive the tenant labels from the code's rules.** A label computed by
  the same logic it checks cannot catch that logic being wrong. The labels
  are written out, and `load()` only checks they are consistent.
