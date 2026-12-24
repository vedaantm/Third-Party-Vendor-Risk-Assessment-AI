# ADR 0024: An evaluation runs on the company the user picked

- **Status:** accepted
- **Date:** 2026-12-24
- **Phase:** 2
- **Builds on:** ADR 0023 (the company directory), ADR 0022 (eval replay)

## Context

ADR 0023 built a directory of companies and a search that never guesses.
The evaluation still started from a typed name, and three collectors
turned that name back into identifiers on their own:

| Collector | How it found the company | What went wrong (recorded, ADR 0022) |
|---|---|---|
| Financials (yfinance, Macrotrends) | Yahoo search, first result | IBM: the acronym failed a word check against "International Business Machines Corporation", so the financials were empty |
| SEC filings (EDGAR) | The same Yahoo hit's ticker, then an EDGAR name search | A name search can attach another company's 10-K, and its certifications are then marked VERIFIED_REGISTRY, the highest evidence tier |
| Website (trust pages) | The same Yahoo hit's website, checked for a word of the name in the host | TCS: `tcs.com` contains no word of "Tata Consultancy Services", so the site was rejected |

The owner's requirement is that no step makes an identity decision the
user did not make.

## Decision

### One identity, fixed before the evaluation starts

`app/services/companies/identity.py` defines `VendorIdentity`: the
company id, the name it is evaluated under, every name it is known by,
and its identifiers (Yahoo symbol, exchange and ticker, CIK, LEI,
country, domain). There are three kinds:

- **listed:** in the directory, with its primary listing (ADR 0023's
  rule) and its website.
- **registered:** a GLEIF legal entity: legal name, country and LEI.
- **unlisted:** the user said it is not listed, or no listed company has
  that name.

`POST /evaluate` builds the identity before it spends anything (model
capacity, the org's limits). The rules:

| Request | Result |
|---|---|
| `company_id` from `GET /companies/search` | That company. `vendor_name` must be one of its names, ignoring case, punctuation and legal suffixes; otherwise 422 |
| `company_id: "unlisted"` | Unlisted, evaluated by name |
| No `company_id`, and the name matches listed companies | **409** `company_choice_required`, with the candidates. One match counts too: "Vanta" matches exactly one directory entry, an unrelated over-the-counter company |
| No `company_id`, and no listed company has the name | Unlisted |
| An unknown or malformed id | 422 |
| Directory never loaded / GLEIF down (for an `lei:` id) | 503 with Retry-After |

The form always sends a `company_id`: the user picks a company or "not
listed" before the form can be submitted. API callers that send only a
name get the 409 and choose.

### Collectors read identifiers; they never search for the company

- **Financials** use the identity's Yahoo symbol. Yahoo's name for the
  symbol must agree with one of the vendor's names (`names_match` either
  way), which catches a ticker reassigned since the directory refresh.
  All known names count, so "IBM" agrees with "International Business
  Machines Corporation". An unlisted vendor gets no market data.
  Macrotrends is asked only for US symbols (no exchange suffix), the
  only ones it covers.
- **EDGAR** reads the identity's CIK and nothing else. The registered
  name is still checked against the vendor's names. There is no
  fallback to a ticker map or a name search: a vendor without a CIK has
  no SEC filing to read.
- **Website:** the directory's website. If there is none, the website
  Yahoo lists for the confirmed symbol. If neither exists, the website
  the user typed (`vendor_website`, offered in the form only when the
  directory has none, and refused if it contradicts the directory's).
  The page fetcher's public-address check (ADR 0020) applies to it like
  any other URL.
- **Sanctions (OFAC), news, Wikipedia, the CSA STAR and FedRAMP
  registries, RAG** are searched by the name, as before. That name is
  now one the user confirmed.

### A named certification is not a proven one

With the right domain, IBM's trust pages were read for the first time.
Its compliance page is a menu ("SOC 1 SOC 2 ISO 27001 …"): it names 13
certifications, so the web search was skipped, and the judge then kept
none of them. A bare name is too short to count as evidence (ADR 0020),
and that rule is right. The skip was decided on names before anything
was proven.

Now, when the vendor's own pages name three or more certifications but
fewer than three survive the judge, the search runs as well, and the
judge sees only the new pages. A certification keeps the evidence it
was first verified with. This costs at most one more judge request, so
an evaluation now budgets three certification checks instead of two
(`CERT_JUDGE_REQUESTS`, ADR 0021). The agents, not the judge, limit how
many evaluations fit in a day, so the daily number does not change. A
quote rejected for being too short is now logged as `too_short`, not
`not_in_passage`.

### Currency

With worldwide symbols (Tokyo, Seoul, Hong Kong, ...), the old five-entry
suffix table would have reported yen or won figures without a currency.
The currency is now the one Yahoo states: `financialCurrency`, else the
quote's `currency`.

### What is stored

- The job result and `evaluations.vendor_identity` (migration 0010) keep
  the identity, and the results page says "Evaluated as …".
- The audit event `evaluation.requested` records the company id and kind.
- The certification cache is keyed by the company (`wd:Q37156`, or
  `unlisted:<name>`), not by the typed name. Two companies called "TCS"
  no longer share an entry. Entries written under the old keys are not
  read again, and expire within their 7-day lifetime.

### Evals

Each golden case stores its identity whole (`golden_dataset.json` 1.2),
so recording and replay need no database. The identities were generated
with `identify()` from the directory and checked by hand. case-011
(Vanta) is unlisted, with the website a user would type. Snapshots move
to schema 2: `financials` and `certifications` are recorded against the
identity, so a snapshot cannot be replayed for another company of the
same name. All 12 were recorded again.

## Consequences

- IBM's financials and filing, and TCS's website, are read correctly.
  The identity is decided once, by the user, and is shown on the result.
- An unlisted vendor gets no Yahoo or EDGAR data. Before, it got
  whatever a name search returned, usually rejected and occasionally
  another company's. This loses data only for an unlisted vendor that
  files with the SEC anyway, which is rare and was never found reliably.
- Without a website, an unlisted vendor's certifications are still found
  by a web search filtered on its name. That evidence stays CORROBORATED
  at most. The website field removes this for users who fill it in.
- Some Wikidata labels are poor ("Novo" for Novo Nordisk). The form
  sends the label, and the API accepts any of the company's names.
- Known and not addressed here:
  - OFAC fuzzy matching still flags Accenture against "ACCENTURE
    BUILDING MATERIALS" (a separate item).
  - Absolute figures in a currency other than USD (EBITDA in yen) still
    feed the operational agent's size bands unconverted. The currency is
    now labelled, but there is no conversion yet.
- An API change: a name-only request for a listed company now gets 409
  instead of a guess.

## Alternatives considered

- **Auto-use a single match:** rejected (the Vanta measurement, ADR 0023).
- **Keep name searches as a fallback when an identifier is missing:**
  rejected. A fallback is a guess, and the guesses are what failed.
- **Resolve the identity again in the background task:** rejected. The
  directory could change between request and run. The identity is
  resolved once and passed along whole.
