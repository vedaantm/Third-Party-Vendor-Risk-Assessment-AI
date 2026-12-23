# ADR 0020: Certification discovery from trust pages, patterns and a quote-checked judge

- **Status:** accepted
- **Date:** 2026-12-22
- **Phase:** 2

## Context

> Two statements below ("Private vendors were not found" and "Marketing …
> got through") were not measured; see ADR 0021, "Corrections to earlier
> records".

The registries (SEC EDGAR, FedRAMP, CSA STAR) cover few vendors well. For
the rest, certifications came from a web fallback (`cert_pipeline.py`):

- Three DuckDuckGo searches (the `ddgs` library), then up to 6 result
  pages fetched.
- **Only the first 2,000 characters** of each page went to gpt-oss-20b,
  which listed the certifications it saw. A cert halfway down a trust page
  was never seen, and the model's word was taken without evidence.
- **Private vendors were not found.** With no stock listing there was no
  domain, and JumpCloud, Ping Identity and CyberArk came back empty.
- **Marketing, inherited certs and risk language got through.** "Helps
  customers achieve SOC 2", a cloud provider's certifications, and "if we
  fail to obtain FedRAMP authorization" in a 10-K were all at the model's
  discretion.
- **Dead code.** `cert_discovery_agent.py`, an older 120b tool loop, was
  never imported.

## Decision

New package `app/services/certs/`, in this order:

### 1. The vendor's own pages first (`fetch.py`, `web.py`)

- **Domain:** from the vendor's listed website, checked against its name
  (unchanged logic).
- **Direct trust pages:** fetched with httpx before any search:
  `trust.`, `security.` and `compliance.<domain>`, then `/trust`,
  `/trust-center`, `/security`, `/compliance`, `/security/compliance`,
  `/legal/compliance` and `/certifications`.
- **One hop of links** on those pages whose URL or text looks like
  compliance (at most 6). Pages that redirect off the domain, such as
  sign-in pages, are dropped.
- **Images:** their alt text is kept. Trust pages often show
  certifications only as badges.
- **Fetching safety (threat note T-5):**
  - only public addresses, checked at every redirect hop;
  - robots.txt honoured;
  - at most 5 MB per response;
  - HTML and PDF only.

### 2. Search only when needed (`search.py`)

- **When:** only if the vendor's pages name fewer than 3 distinct
  certifications.
- **Engine:** SearXNG, a self-hosted metasearch engine: a new compose
  service, pinned by digest, reached through its JSON API. DDGS remains
  the fallback when SearXNG is unset or fails.
- **Which results are kept:**
  - with a known domain: results on that domain;
  - without one: results whose host carries the vendor's name. That is
    what finds private vendors (JumpCloud → jumpcloud.com/security).
- **Editorial pages are skipped:** blog, glossary, "what is", learn,
  resources, careers and similar paths. They name certifications without
  claiming them; a live Okta run took its evidence from an "identity-101"
  article until they were.

### 3. Patterns, not the model, find the mentions (`patterns.py`)

- **What is matched:** each of the 20 tracked certifications has a
  pattern for how vendors write it ("SOC 2 Type II", "ISO/IEC
  27001:2022", "PCI-DSS", "Fed RAMP"). Lists such as "ISO 27001, 27017
  and 27018" count for each number.
- **Passages:** the whole page is scanned, and each hit becomes a passage
  of the hit ±300 characters, with nearby hits merged.
- **No hits, no model call.**
- **Regulations** (GDPR, CCPA, HIPAA, SOX, FCPA) are listed as disclosed
  straight from the patterns, and never judged as certifications.

### 4. A small model judges, and must quote (`judge.py`, prompt `cert_judge.v1`)

- **Model:** gpt-oss-20b reads at most 16 passages (3 per certification)
  in one call.
- **Output:** for each mention, a status (`holds`, `in_progress`,
  `expired`, `not_the_vendor` or `not_a_claim`) and a quote, as a JSON
  schema.
- **A finding is accepted only if code confirms all three:**
  - the status is `holds`;
  - the quote is copied word for word from the passage it cites;
  - the quote itself names that certification. A Type II claim whose
    quote names no type is kept as plain SOC2.
- **Evidence:** each accepted finding is stored as
  `CERT — "quote" [source: URL]`, so a reviewer can check it.
- **Medium reasoning effort, not low.** At low effort the model
  paraphrased its quotes, and the check then rejected true findings.
- **Rejected or empty answers:**
  - Groq rejected a whole answer because one item named a certification
    off the list ("CBPR"), even in strict mode. So the name is a plain
    string checked in code, and a rejected answer is salvaged item by
    item.
  - An empty answer is retried once with twice the room.
  - If the model is unavailable, nothing is claimed, and "uncertain" says
    the mentions went unchecked.
- **EDGAR uses the same judge.** The 10-K's compliance windows go through
  it, so risk-factor language no longer counts as holding a
  certification.

### Cache

- **Redis:** the key version moves from `cert:v2` to `cert:v3`.
- **Postgres:** the `cert_cache` table keeps rows for up to 7 days.
  Deploying this needs `DELETE FROM cert_cache;`, or `CERT_CACHE_VALID_AFTER`
  set to the deploy date.

## Evidence

- **Labelled fixtures** in `tests/fixtures/cert_pages/`: invented vendor
  pages covering a trust centre with badges, product marketing, inherited
  cloud certifications, a lapsed certificate, 10-K risk language, a job
  posting, and a page with no mentions.
  - The live judge found **8 of 8** held certifications with **0 false
    claims**, in three repeated runs.
  - `test_live_judge_on_labelled_pages` reruns this with `-m live`.
- **Live, real vendors** (web path only):

  | Vendor | Before | After |
  |---|---|---|
  | JumpCloud | nothing (no domain) | SOC2_Type2, ISO27001, ISO27701 |
  | Ping Identity | nothing (no domain) | SOC2_Type2, ISO27001, ISO27017, ISO27018, ISO22301, CSA_STAR |
  | CrowdStrike | — | SOC2, PCI_DSS, FedRAMP, CSA_STAR, ISO27001 |
  | Okta | — | ISO27001, ISO27017, ISO27018, SOC2_Type2, CSA_STAR (from Okta's security documentation PDF) |

  Every finding is backed by a quote from the vendor's own page.
- **Prompt process:** `make eval-smoke` does not exist yet (the eval
  harness is a Phase 2 item), so these fixtures stand in for it for this
  new prompt.

## Consequences

- **Trust portals drawn by JavaScript** (trust.okta.com, SafeBase,
  Vanta, Drata) give a plain fetch no text. Their content is often
  reachable through linked PDFs or search, as with Okta, but not always.
  Rendering them needs a headless browser: a later option, not added now
  (cost and attack surface).
- **One more container:** SearXNG asks public engines, which can throttle
  it. DDGS remains the fallback, and "uncertain" records when nothing
  could be checked.
- **Pattern coverage:** a certification written in a form no pattern
  covers is missed. The cost is recall, not a false claim, and new forms
  are a one-line pattern plus a test.
- **Run-to-run variation:** search results and the model vary a little
  between runs (e.g. Okta's passages: 4 one run, 5 the next). The quote
  check keeps that variation out of what is claimed. Measuring it belongs
  to the eval harness.
