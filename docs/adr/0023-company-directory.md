# ADR 0023: A company directory, so a vendor's identity is never guessed

- **Status:** accepted
- **Date:** 2026-12-23
- **Phase:** 2

## Context

An evaluation starts from a vendor name the user typed. Until now the
system turned that name into a stock ticker, an SEC number (CIK) and a
website with fuzzy matching and LLM judgement. Recording the eval
snapshots (ADR 0022) showed where that goes wrong:

- **IBM:** the acronym did not match "International Business Machines",
  so the ticker was rejected and the financial data came back empty.
- **TCS:** the `tcs.com` domain was rejected for the same reason.
- A name can honestly mean several companies, and the old path picked
  one without saying so.

The owner's requirement is that the system **never makes an ambiguous
identity decision**. When a name could mean several companies, the user
picks. When it means none, the vendor is evaluated as unlisted and
labelled that way.

This ADR covers the directory and its search (this PR). Passing the
chosen company through the evaluation pipeline is the next PR.

## Decision

### Sources (all free, no keys)

| Source | What it gives | Measured on 2026-12-23 |
|---|---|---|
| Wikidata (SPARQL) | Companies with a current stock listing worldwide: names, aliases, tickers, exchanges, country, website, LEI, CIK | 14,763 companies, 206 exchanges, about 18 s per query |
| SEC `company_tickers_exchange.json` | Every US-listed company with its CIK | 7,935 companies |
| GLEIF API (live, per search) | Registered legal entities, listed or not, by LEI | No key, about 60 requests a minute |

Wikidata and the SEC list are merged into one table, `companies`
(20,486 companies after the first refresh). GLEIF is queried live,
because its more than 2 million entities are too many to copy, and it is only
used to show registered private companies next to the listed ones.

Listings with an end date (delisted) are left out. When Wikidata
disagrees with itself about a company's LEI, CIK or country, that value
is left empty rather than picked.

### Merging the SEC list into Wikidata, without guessing

1. **By CIK**, when exactly one Wikidata company has that CIK.
2. Otherwise **by ticker and US exchange**, when exactly one Wikidata
   company has that listing and Wikidata does not give it a different
   CIK.
3. Otherwise the SEC company becomes its own entry (`sec:<cik>`).

So a doubtful join produces two entries the user can see, never one
wrong entry. This is how Infosys, which has no ticker in Wikidata, is
still found.

### Matching is exact and deterministic

There is no fuzzy matching and no LLM in the directory. Names, aliases
and tickers are normalised (case, accents, punctuation, legal suffixes
such as "Inc", "Ltd" or "Group"), then compared exactly. Search ranks an
exact name first, then an exact ticker, then a name starting with the
text, then a later word starting with it. Ties go to the company with
more listings, then to the name. The same input always gives the same
list.

Measured on the real data: "IBM" and "International Business Machines"
both give IBM, one company. "TCS" gives three: Tata Consultancy Services
(NSE), The Container Store (NYSE) and T-Bank (alias "TCS Group").
"SAP" gives SAP (Frankfurt) and Sappi (JSE: SAP).

### The user always confirms; nothing is picked automatically

A single match is **not** safe to use without the user seeing it.
Measured: "Vanta" matches exactly one directory entry, "VANTA HOLDINGS
INC." on the US over-the-counter market, which is not the compliance
company Vanta (a private company with no LEI). So the form (next PR)
always shows the candidates with their country and exchange, and the
user either picks one or chooses "not listed". The evaluation then
carries the chosen `company_id`, and no later step resolves the name
again.

### Yahoo symbols are built, not searched

Each exchange in `exchanges.py` records its Yahoo Finance suffix and
quirks: Hong Kong pads to four digits, Nordic share classes take a dash
(`ERIC-B.ST`), and US class shares use a dash (`BRK-B`). Exchanges where
Yahoo returned no data when measured (BSE codes, Nagoya, Moscow and
others) have no suffix, so no symbol is offered. 18 of 20 sampled
symbols returned data when measured.

### Storage and safety

- `companies` is public reference data, the same for every org, so it
  has no `org_id` and no row-level security. The app's database role
  gets `SELECT` only: it can read the directory but never change it
  (tested in `test_rls.py`). Only the refresh job, which uses the
  migration role, writes.
- The refresh (`make companies-refresh`, and weekly in the
  `companies-refresh` compose service) replaces the whole table in one
  transaction. It refuses to write when a source fails, answers in an
  unexpected shape, returns far fewer companies than expected (under
  10,000 from Wikidata or 5,000 from the SEC), or would shrink the table
  by more than 20%. `--force` overrides only the shrink check. A failed
  refresh leaves the previous directory in place.
- Temporary errors (429 and 5xx) are retried after 15, 60 and 120
  seconds. A real refresh hit a Wikidata 502 before this was added.
- The API reloads the directory at most every 5 minutes when a newer
  refresh exists, and reports it as stale after 30 days.
- GLEIF answers are cached in Redis for a day. If GLEIF is down, search
  still returns listed companies and says `registered_search:
  unavailable`.

## Consequences

- The IBM and TCS identity failures are fixed at the source, once the
  pipeline uses the chosen company (next PR).
- Coverage is honest, not complete. A listed company that is missing
  from Wikidata's tickers and is not US-listed will only appear through
  GLEIF (as registered, without a ticker) or not at all. The user then
  evaluates it as unlisted, which is labelled, never guessed.
- Wikidata's main label is sometimes odd: Novo Nordisk's is "Novo". The
  full name is in `also_known_as`, and search finds it by either.
- The directory depends on Wikidata's public endpoint being up once a
  week. When it is down, the previous directory is kept.

## Alternatives considered

- **Fuzzy or LLM matching:** rejected. Both give a confident answer to
  an ambiguous name, which is the failure being fixed.
- **Auto-picking a single match:** rejected after the Vanta measurement.
- **A paid identifier service (OpenFIGI with a key, commercial
  datasets):** not needed, and the owner chose free tools only.
- **Copying all of GLEIF:** more than 2 million mostly unlisted entities,
  a large download, for a search that the live API already answers.
