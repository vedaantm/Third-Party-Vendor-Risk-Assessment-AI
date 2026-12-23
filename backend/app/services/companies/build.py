# backend/app/services/companies/build.py

"""
Building the company directory from its sources (ADR 0023).

  Wikidata  listed companies worldwide: names in English and their
            aliases ("IBM", "TCS"), current tickers and exchanges,
            official websites, LEI, SEC CIK, country. CC0.
  SEC       company_tickers_exchange.json: every company with a ticker
            that files with the SEC (US listings and foreign companies'
            US listings), with its CIK. Public domain.

Merged deterministically:

  - An SEC company joins the Wikidata company with the same CIK, or else
    the one Wikidata company listed with the same ticker on the same US
    exchange. Two candidates: no join (each stays its own entry).
  - A Wikidata company with two different CIKs or LEIs keeps neither:
    an identifier the sources disagree on is not used.

A refresh that comes back much smaller than expected is refused (the old
directory stays), so a broken download cannot empty it.
"""

import collections
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.log import get_logger
from app.services.companies.exchanges import EXCHANGES, SEC_EXCHANGES, yahoo_symbol
from app.services.edgar_pipeline import EDGAR_HEADERS

log = get_logger(__name__)

WIKIDATA_SPARQL = "https://query.wikidata.org/sparql"
SEC_TICKERS = "https://www.sec.gov/files/company_tickers_exchange.json"
USER_AGENT = "VendorIQ-company-directory/1.0 (open-source vendor risk tool)"
# Measured 2026-12-23: 15,654 Wikidata companies with a current ticker;
# the SEC file lists about 8,000 companies. Far fewer means a broken download.
# Wikidata's query service is often busy (502s seen 2026-12-23): temporary
# errors are retried after these waits, in seconds
RETRY_WAITS = (15, 60, 120)
TEMPORARY = frozenset({429, 500, 502, 503, 504})
MIN_WIKIDATA_COMPANIES = 10_000
MIN_SEC_COMPANIES = 5_000

# Listings with an end date (delisted) are left out
LISTINGS_QUERY = """
SELECT ?item ?ticker ?exchange ?label ?mul ?website ?lei ?cik ?iso WHERE {
  ?item p:P414 ?st . ?st ps:P414 ?exchange ; pq:P249 ?ticker .
  FILTER NOT EXISTS { ?st pq:P582 ?ended }
  OPTIONAL { ?item rdfs:label ?label FILTER(LANG(?label) = "en") }
  OPTIONAL { ?item rdfs:label ?mul FILTER(LANG(?mul) = "mul") }
  OPTIONAL { ?item wdt:P856 ?website }
  OPTIONAL { ?item wdt:P1278 ?lei }
  OPTIONAL { ?item wdt:P5531 ?cik }
  OPTIONAL { ?item wdt:P17 ?country . ?country wdt:P297 ?iso }
}"""
ALIASES_QUERY = """
SELECT ?item ?alias WHERE {
  ?item p:P414 ?st . ?st pq:P249 ?t .
  FILTER NOT EXISTS { ?st pq:P582 ?ended }
  ?item skos:altLabel ?alias FILTER(LANG(?alias) = "en")
}"""


class SourceError(Exception):
    """A source could not be read, or came back too small to trust."""


@dataclass
class Listing:
    ticker: str
    exchange_id: str  # Wikidata item id of the exchange

    def as_dict(self) -> dict:
        exchange = EXCHANGES.get(self.exchange_id)
        return {
            "ticker": self.ticker,
            "exchange_id": self.exchange_id,
            "exchange": exchange.name if exchange else None,
            "mic": exchange.mic if exchange else None,
            "yahoo_symbol": yahoo_symbol(self.ticker, self.exchange_id),
        }


@dataclass
class Record:
    company_id: str  # "wd:Q37156", or "sec:0000051143" for SEC-only companies
    name: str
    names: list[str] = field(
        default_factory=list
    )  # every name it is known by, name first
    country: str | None = None
    cik: str | None = None  # 10 digits
    lei: str | None = None
    websites: list[str] = field(default_factory=list)
    listings: list[Listing] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)

    def add_name(self, name: str | None) -> None:
        name = clean(name or "")
        if name and name not in self.names:
            self.names.append(name)

    def add_listing(self, ticker: str, exchange_id: str) -> None:
        listing = Listing(ticker.strip(), exchange_id)
        if listing.ticker and listing not in self.listings:
            self.listings.append(listing)


_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def clean(text: str) -> str:
    """A name without control characters or runs of whitespace."""
    return " ".join(_CONTROL.sub(" ", text).split())


def _qid(uri: str) -> str:
    return uri.rsplit("/", 1)[-1]


def _value(binding: dict, key: str) -> str | None:
    cell = binding.get(key)
    return cell["value"] if cell else None


def _one(values: set[str], company: str, what: str) -> str | None:
    """The identifier if the source gives exactly one; two different ones are not used."""
    if len(values) == 1:
        return next(iter(values))
    if values:
        log.info(
            "companies.conflicting_identifier",
            company=company,
            kind=what,
            values=sorted(values),
        )
    return None


def wikidata_records(
    listing_rows: list[dict], alias_rows: list[dict]
) -> dict[str, Record]:
    grouped: dict[str, list[dict]] = collections.defaultdict(list)
    for row in listing_rows:
        grouped[_qid(row["item"]["value"])].append(row)
    aliases: dict[str, list[str]] = collections.defaultdict(list)
    for row in alias_rows:
        aliases[_qid(row["item"]["value"])].append(row["alias"]["value"])

    records: dict[str, Record] = {}
    for qid, rows in grouped.items():
        label = next((v for r in rows if (v := _value(r, "label"))), None) or next(
            (v for r in rows if (v := _value(r, "mul"))), None
        )
        if not label:
            continue  # no name in English: nothing to show or match on
        record = Record(
            company_id=f"wd:{qid}", name=clean(label), sources=[f"wikidata:{qid}"]
        )
        record.add_name(label)
        for alias in sorted(aliases.get(qid, [])):
            record.add_name(alias)
        for r in rows:
            record.add_listing(r["ticker"]["value"], _qid(r["exchange"]["value"]))
        record.websites = sorted({v for r in rows if (v := _value(r, "website"))})
        record.lei = _one(
            {v.upper() for r in rows if (v := _value(r, "lei"))}, qid, "lei"
        )
        record.cik = _one(
            {v.zfill(10) for r in rows if (v := _value(r, "cik")) and v.isdigit()},
            qid,
            "cik",
        )
        record.country = _one(
            {v.upper() for r in rows if (v := _value(r, "iso"))}, qid, "country"
        )
        records[qid] = record
    return records


def merge_sec(records: dict[str, Record], sec: dict[str, Any]) -> list[Record]:
    """SEC rows joined to Wikidata companies; companies only the SEC knows added as their own."""
    fields = sec["fields"]
    rows = [dict(zip(fields, row, strict=True)) for row in sec["data"]]
    by_cik: dict[str, list[dict]] = collections.defaultdict(list)
    for row in rows:
        by_cik[str(row["cik"]).zfill(10)].append(row)

    ciks: dict[str, list[Record]] = collections.defaultdict(list)
    for r in records.values():
        if r.cik:
            ciks[r.cik].append(r)
    wd_by_cik = {
        cik: rs[0] for cik, rs in ciks.items() if len(rs) == 1
    }  # shared: unused
    wd_by_listing: dict[tuple[str, str], list[Record]] = collections.defaultdict(list)
    for r in records.values():
        for listing in r.listings:
            wd_by_listing[(listing.ticker.upper(), listing.exchange_id)].append(r)

    out = list(records.values())
    for cik, sec_rows in sorted(by_cik.items()):
        listings = [
            (row["ticker"], SEC_EXCHANGES.get(row["exchange"] or ""))
            for row in sec_rows
        ]
        target = wd_by_cik.get(cik)
        if target is None:
            matches = {
                id(r): r
                for t, ex in listings
                if ex
                for r in wd_by_listing.get((t.upper(), ex), [])
            }
            if len(matches) == 1:
                target = next(iter(matches.values()))
                if target.cik and target.cik != cik:
                    target = None  # Wikidata says another CIK: do not join
        if target is None:
            target = Record(
                company_id=f"sec:{cik}", name=clean(sec_rows[0]["name"]), country=None
            )
            target.add_name(sec_rows[0]["name"])
            out.append(target)
        target.cik = target.cik or cik
        target.add_name(sec_rows[0]["name"])
        target.sources.append(f"sec:{cik}")
        for ticker, exchange_id in listings:
            if exchange_id:
                target.add_listing(ticker, exchange_id)
    return out


def _request(send) -> httpx.Response:
    """send(), retried after RETRY_WAITS on a temporary error (busy, timed out)."""
    for wait in (*RETRY_WAITS, None):
        try:
            response = send()
            if response.status_code not in TEMPORARY:
                response.raise_for_status()
                return response
            problem = f"HTTP {response.status_code}"
        except httpx.TransportError as e:
            problem = f"{type(e).__name__}: {e}"
        if wait is None:
            raise SourceError(
                f"a source could not be read: {problem}, after "
                f"{len(RETRY_WAITS)} retries"
            )
        log.warning("companies.source_retry", problem=problem, wait_s=wait)
        time.sleep(wait)
    raise AssertionError("unreachable")  # pragma: no cover


def _sparql(client: httpx.Client, query: str) -> list[dict]:
    response = _request(
        lambda: client.post(
            WIKIDATA_SPARQL,
            data={"query": query},
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/sparql-results+json",
            },
            timeout=180,
        )
    )
    # strict=False: a few Wikidata names hold raw control characters, which
    # strict JSON refuses (seen 2026-12-23); clean() removes them from names
    return json.loads(response.content, strict=False)["results"]["bindings"]


def fetch(client: httpx.Client) -> list[Record]:
    """Read every source and merge them; SourceError if any is missing or too small."""
    try:
        listing_rows = _sparql(client, LISTINGS_QUERY)
        alias_rows = _sparql(client, ALIASES_QUERY)
        sec = _request(
            lambda: client.get(SEC_TICKERS, headers=EDGAR_HEADERS, timeout=60)
        ).json()
    except (httpx.HTTPError, ValueError, KeyError) as e:
        raise SourceError(f"a source could not be read: {type(e).__name__}: {e}") from e

    try:
        records = wikidata_records(listing_rows, alias_rows)
    except (KeyError, TypeError, AttributeError) as e:
        raise SourceError(
            f"Wikidata's answer had an unexpected shape ({type(e).__name__}: "
            f"{e}); the directory was not changed"
        ) from e
    if len(records) < MIN_WIKIDATA_COMPANIES:
        raise SourceError(
            f"Wikidata gave {len(records)} companies, expected at least "
            f"{MIN_WIKIDATA_COMPANIES}; the directory was not changed"
        )
    sec_companies = len({row[0] for row in sec.get("data", [])})
    if sec_companies < MIN_SEC_COMPANIES:
        raise SourceError(
            f"the SEC list gave {sec_companies} companies, expected at least "
            f"{MIN_SEC_COMPANIES}; the directory was not changed"
        )
    try:
        merged = merge_sec(records, sec)
    except (KeyError, TypeError, ValueError) as e:
        raise SourceError(
            f"the SEC list had an unexpected shape ({type(e).__name__}: {e}); "
            "the directory was not changed"
        ) from e
    log.info(
        "companies.fetched", wikidata=len(records), sec=sec_companies, total=len(merged)
    )
    return merged
