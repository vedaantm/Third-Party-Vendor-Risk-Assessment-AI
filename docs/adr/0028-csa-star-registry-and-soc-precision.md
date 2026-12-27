# ADR 0028: CSA STAR from the public registry, and the most precise SOC name

- **Status:** accepted
- **Date:** 2026-12-24
- **Phase:** 2 (certification accuracy)
- **Builds on:** ADR 0020 (cert discovery and the judge), ADR 0024 (vendor identity)
- **Changes:** ADR 0020's "a bare name is not evidence" rule, for the vendor's own trust pages only

## Context

A check of real results against the vendors' own pages (Workday, SAP)
found three faults in certification discovery.

**CSA STAR came from a demo list.** `csa_star_connector.py` held 22
hand-written entries, because the registry's API (star.watch) needs a
paid membership. The list was wrong where it could be checked: it put
Workday and Salesforce at Level 2 (both are Level 1 on the registry),
Accenture at Level 1 (it holds a Level 2 STAR Certification), and listed
Infosys, Wipro, Cognizant and HCL, none of which is in the registry at
all. Every one of those results was reported as `VERIFIED_REGISTRY`
or `CORROBORATED`, and the compliance agent counts a `VERIFIED_REGISTRY`
CSA STAR as Level 2's third-party audit, an ISO 27001 substitute.

**SOC 2 Type II was recorded as plain SOC 2.** Workday's page says "SOC 2
Type II". The judge answered "SOC2" with the quote "soc2-type-2 SOC 2
Type II", and the code accepted the less precise name. Its next run
answered "SOC2_Type2" for the same page: the result depended on the
model's mood. `SOC2_Type2` is what IT and finance vendors are required to
hold, so the plain name cost a missing-certification penalty.

**SOC 3 was dropped.** Workday's trust portal lists its badges as
"soc3 SOC 3", "iso-27001 ISO 27001", and so on. The judge said SOC 3
holds, but its quote, "soc3 SOC 3", is 10 characters, under ADR 0020's
12-character minimum for evidence. The ISO 27001 badge passed only
because its text is longer. "CSA STAR 1" was dropped the same way.

## Decision

### CSA STAR from the public registry

The registry at cloudsecurityalliance.org/star/registry is public and
free. Its robots.txt allows the registry pages. A lookup:

1. **Index.** `/star/registry/suggestions` returns every organization
   with its service names as JSON (3,146 on 2026-12-24). It is fetched
   once a day. An index under 1,000 organizations is treated as a broken
   endpoint, not as "nobody is listed".
2. **Match.** One of the vendor's names must equal an organization's
   name, legal suffixes aside ("Workday" = "Workday Inc."). Failing that,
   it must equal one of the organization's service names: IBM is listed
   as the organization "IBM Cloud" with the service "IBM Corporation".
   Equality, not prefix: "Okta" is not "Oktawave S.A." and "Tata Motors"
   is not "Tata Consultancy Services Ltd". Aliases that are one short
   word ("TCS", "ITL", "SFDC") are not used: across 3,000 organizations
   an acronym names someone else too often. The vendor's own name always
   counts. Two matching organizations is a guess, and claims nothing.
3. **Listings.** The search page gives the organization's page, which
   lists each service and the STAR levels it was assessed at.
4. **Assessments.** A service's page shows each assessment, its date,
   and "(Deprecated)" or "(Expired)" once it has lapsed. Level 2
   services are read first, and the first current Level 2 assessment
   ends the search. At most 8 service pages are read.

| Highest current assessment | Tier |
|---|---|
| Level 2: STAR Certification, Attestation, C-STAR (third-party audits) | `VERIFIED_REGISTRY` |
| Level 1: CAIQ self-assessment | `CORROBORATED` |
| Only lapsed ones, or any marker other than "Expiring Soon" | nothing |

STAR for AI and partner entries (EU Cloud CoC, ISO 42001) are not CSA
STAR levels and are ignored. Each result carries `csa_star_status`
(`current`, `lapsed`, `not_listed`, `ambiguous`, `unavailable`) and, when
found, evidence naming the assessment, its service, its date and its
page.

A lookup takes about 2 seconds: the index (once a day), one search, the
organization's page and usually one service page.

**The registry decides CSA STAR's tier.** A 10-K that says "CSA STAR"
does not say which level. When the registry has a current assessment,
its tier replaces the filing's. When it has nothing current, the
filing's mention stands.

**An unreadable registry is not an absent listing.** Discovery results
now carry `sources_unavailable`. A result missing a registry is not
written to the certification cache, which would otherwise keep it for a
week.

The paid-API path (`DEMO_MODE`, star.watch, `CSA_STAR_API_KEY`) is
removed. An old `.env` that still sets the key loads as before: unknown
keys are ignored.

### The most precise SOC 2 name

When the judge answers "SOC2", `verify()` checks the quote it gave. If
the quote names exactly one report type, right beside "SOC 2" ("SOC 2
Type II", "SOC 2 (Type 2)", "soc2-type-2", "Type II SOC 2"), the finding
becomes `SOC2_Type1` or `SOC2_Type2`. A quote naming both types ("SOC 2
Type I and Type II", "SOC 2 Type I, working towards Type II") or one a few
words away ("SOC 2 audit, Type II") keeps plain `SOC2`. Only the model's
own quote is read, never the text around it. SOC 1 has no type in the
certification vocabulary, so nothing changes there.

Within one judge call, plain `SOC2` is already dropped when a type is
found. Discovery now applies the same rule across sources (a filing and
the web, or two judge calls). Plain `SOC2` stays only when it is better
evidenced than the typed name: a 10-K's "SOC 2" (`VERIFIED_REGISTRY`)
next to a trust page's "Type II" (`CORROBORATED`) keeps both.

### Badges on the vendor's own trust page

A quote under 12 characters is still rejected, with one exception. The
quote is accepted when it is part of a list of at least three
certification names, each within 30 characters of the last, **and** the
passage is on the vendor's own trust page. A trust page here is one of
the pages `trust_page_urls` names for the vendor's domain: the
`trust.`, `security.` and `compliance.` subdomains, or `/trust`,
`/compliance`, `/certifications` and the other fixed paths. The judge
must still say "holds". The evidence is then the stretch of the list
around the quote, word for word.

A list ends at a comma, "and", "or", "&" or a sentence end. Badge walls
do not use them; prose does. The exception is this narrow because ADR
0024 met the case it guards against: a page that lists certification
names may be a menu. On an IT services firm's services pages, "SOC 2 |
ISO 27001 | PCI DSS" lists what it sells, not what it holds. Filings,
search results and every other page keep the 12-character rule
unchanged.

### Cache version

Cached discovery results from before this change hold the demo list's
tiers. `CERT_CACHE_VERSION` (now 4) is part of the cache key in Redis
(`cert:v4:…`) and in the database (`v4:…`), so old results are never
read again. Before, only the Redis key had a version, and database rows
needed a manual `CERT_CACHE_VALID_AFTER`.

### Eval labels

`golden_dataset.json` 1.3 takes CSA STAR levels from the registry. It
removes `CSA_STAR` from Infosys's and Wipro's expected certifications,
since neither is listed, and corrects the stated levels for Workday,
Salesforce (Level 1) and Accenture (Level 2). Version 1.2 had them from
the demo list.

## Measured

Certification discovery run live on all 12 golden cases (2026-12-24),
scored against the corrected labels, micro-averaged as `make eval-metrics`
does (ADR 0027). "Before" is the certification result recorded in each
case's snapshot.

| | Precision | Recall | F1 | TP / FP / FN |
|---|---|---|---|---|
| Before (snapshots, demo list) | 56.1% | 66.1% | 60.7% | 37 / 29 / 19 |
| After (this change) | 62.9% | 69.6% | 66.1% | 39 / 23 / 17 |

What moved because of this change:

- **Workday:** missed `SOC2_Type2` and `SOC3`, and recorded plain `SOC2`.
  It now matches its label except `NIST_CSF`.
- **Infosys, Wipro:** the false `CSA_STAR` is gone.
- **CSA STAR tiers:** Workday and Salesforce went from `VERIFIED_REGISTRY`
  to `CORROBORATED` (Level 1), and Accenture went the other way (Level 2).
  Vanta's only listing has lapsed, so it gets none.

Some of the difference is the live web, not this change. Pages and
search results differ between runs, as with IBM and Accenture. One
false-positive class remains, outside this change: Vanta's product page
lists the frameworks its software supports ("SOC 2 ISO 27001 … FedRAMP"),
in a quote long enough to pass the old rule, and the judge said "holds".

## Consequences

- CSA STAR results are true at the time of the lookup, with a dated
  source a reviewer can open. Vendors outside the demo list (about
  3,100 more) are found.
- Vendors the demo list wrongly credited lose CSA STAR, or drop from
  `VERIFIED_REGISTRY` to `CORROBORATED`. Their scores can fall. That is
  the correction, not a regression.
- The registry's HTML is parsed. If CSA redesigns it, the parser finds no
  cards and the result is `unavailable`, logged as `csa_star.unavailable`.
  It never becomes a claim, and the result is not cached. The live test
  `tests/test_csa_star.py::test_live_registry` is the canary.
- The badge exception trusts the judge's "holds" on the vendor's own
  trust pages, where before a length check backed it up. The risk left is
  a trust page that lists a certification the vendor does not hold, under
  a heading the judge misreads.
- Snapshots in `tests/eval/snapshots/` still hold certification results
  recorded with the demo list. They change only with a full re-record
  (`make eval-record FORCE=1`), which also re-records financial data.
  That needs its own run once there is model capacity.
