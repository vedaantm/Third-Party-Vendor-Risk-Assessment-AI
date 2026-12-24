# backend/app/services/companies/directory.py

"""
Looking companies up in the directory (ADR 0023). No model is involved:
every answer comes from comparing normalised names, aliases and tickers.

  resolve(name)   the companies whose name, alias or ticker equals name
                  exactly (after normalising). One: that company. Several:
                  ambiguous, and the caller asks the user to choose; it is
                  never decided here. None: not in the directory.
  search(text)    candidates for the picker, best first.
  get(id)         one company by its id.

The directory is read from the companies table into memory per process
and reloaded when a refresh has written a newer one.
"""

import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Company
from app.db.repositories import CompanyRepository
from app.log import get_logger
from app.services.companies.exchanges import EXCHANGES, US_MAJOR
from app.services.name_matching import core_tokens

log = get_logger(__name__)

RELOAD_CHECK_SECONDS = 300  # how often a process looks for a newer refresh
STALE_AFTER_DAYS = 30  # tickers and names change; older than this is flagged
SEARCH_LIMIT = 10


def normalise(name: str) -> str:
    """ "International Business Machines Corp." -> "international business machines"."""
    return " ".join(core_tokens(name))


@dataclass(frozen=True)
class Entry:
    company_id: str
    name: str
    names: tuple[str, ...]
    country: str | None
    cik: str | None
    lei: str | None
    websites: tuple[str, ...]
    listings: tuple[dict, ...]

    @classmethod
    def from_row(cls, row: Company) -> "Entry":
        return cls(
            row.company_id,
            row.name,
            tuple(row.names),
            row.country,
            row.cik,
            row.lei,
            tuple(row.websites),
            tuple(row.listings),
        )

    def as_dict(self) -> dict:
        primary = primary_listing(self)
        return {
            "company_id": self.company_id,
            "name": self.name,
            "also_known_as": [n for n in self.names if n != self.name][:5],
            "country": self.country,
            "cik": self.cik,
            "lei": self.lei,
            "website": primary_website(self),
            "listings": list(self.listings),
            "primary_listing": primary,
            "kind": "listed",
        }


def host(url: str) -> str | None:
    """ "https://www.ibm.com/us-en" -> "ibm.com"; None for anything that is not a web address."""
    try:
        parts = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return None
    hostname = (parts.hostname or "").lower().removeprefix("www.")
    if parts.scheme not in ("http", "https") or "." not in hostname:
        return None
    return hostname


def primary_website(entry: Entry) -> str | None:
    """
    One website for a company with several, by a fixed rule: the shortest
    host, then the shortest address, then alphabetical. The sources list
    websites in no particular order, and regional sites (ibm.com/in-en,
    tcs.co.jp) are longer than the main one.
    """
    sites = [(h, w) for w in entry.websites if (h := host(w))]
    if not sites:
        return None
    return min(sites, key=lambda hw: (len(hw[0]), len(hw[1]), hw[1]))[1]


def primary_listing(entry: Entry) -> dict | None:
    """
    The listing financials are read from, chosen by a fixed rule: one with
    a Yahoo symbol on an exchange in the company's own country, else on a
    major US exchange, else the first in the exchange table's order.
    """
    priced = [li for li in entry.listings if li.get("yahoo_symbol")]
    if not priced:
        return None
    order = {qid: i for i, qid in enumerate(EXCHANGES)}

    def rank(li: dict) -> tuple[int, int, str]:
        exchange = EXCHANGES.get(li["exchange_id"])
        home = exchange is not None and exchange.country == entry.country
        return (
            0 if home else 1 if li["exchange_id"] in US_MAJOR else 2,
            order.get(li["exchange_id"], len(order)),
            li["ticker"],
        )

    return min(priced, key=rank)


@dataclass
class Index:
    entries: dict[str, Entry] = field(default_factory=dict)
    by_name: dict[str, set[str]] = field(default_factory=dict)  # normalised name -> ids
    by_ticker: dict[str, set[str]] = field(
        default_factory=dict
    )  # upper-case ticker -> ids
    keys: list[tuple[str, str]] = field(
        default_factory=list
    )  # (normalised name, id), for search
    refreshed_at: datetime | None = None

    @classmethod
    def build(cls, entries: list[Entry], refreshed_at: datetime | None) -> "Index":
        index = cls(refreshed_at=refreshed_at)
        for e in entries:
            index.entries[e.company_id] = e
            for name in e.names:
                key = normalise(name)
                if key:
                    index.by_name.setdefault(key, set()).add(e.company_id)
                    index.keys.append((key, e.company_id))
            for li in e.listings:
                index.by_ticker.setdefault(li["ticker"].strip().upper(), set()).add(
                    e.company_id
                )
        return index

    def resolve(self, name: str) -> list[Entry]:
        """Every company the text names exactly: by a name or alias, or as a ticker."""
        ids = set(self.by_name.get(normalise(name), set()))
        ids |= self.by_ticker.get(name.strip().upper(), set())
        return sorted((self.entries[i] for i in ids), key=_size_then_name)

    def search(self, text: str, limit: int = SEARCH_LIMIT) -> list[Entry]:
        query = normalise(text)
        ticker = text.strip().upper()
        if not query and not ticker:
            return []
        scores: dict[str, int] = {}

        def keep(company_id: str, score: int) -> None:
            scores[company_id] = min(score, scores.get(company_id, score))

        for company_id in self.by_name.get(query, ()):
            keep(company_id, 0)  # a name or alias, exactly
        for company_id in self.by_ticker.get(ticker, ()):
            keep(company_id, 1)  # a ticker, exactly
        if query:
            for key, company_id in self.keys:
                if key.startswith(query):
                    keep(company_id, 2)  # a name starts with it
                elif f" {query}" in f" {key}":
                    keep(company_id, 3)  # a later word starts with it
        ranked = sorted(
            scores, key=lambda i: (scores[i], *_size_then_name(self.entries[i]))
        )
        return [self.entries[i] for i in ranked[:limit]]

    def get(self, company_id: str) -> Entry | None:
        return self.entries.get(company_id)

    def status(self) -> dict:
        age = (
            (datetime.now(UTC) - self.refreshed_at).days if self.refreshed_at else None
        )
        return {
            "ready": bool(self.entries),
            "companies": len(self.entries),
            "refreshed_at": self.refreshed_at.isoformat()
            if self.refreshed_at
            else None,
            "stale": age is None or age > STALE_AFTER_DAYS,
        }


def _size_then_name(e: Entry) -> tuple[int, str]:
    # More listings first (a large company before a namesake), then by name
    return (-len(e.listings), e.name.lower())


_index = Index()
_checked_at = 0.0


async def load(db: AsyncSession, *, force: bool = False) -> Index:
    """The directory, reloaded from the database when a refresh has written a newer one."""
    global _index, _checked_at
    if (
        not force
        and time.monotonic() - _checked_at < RELOAD_CHECK_SECONDS
        and _index.entries
    ):
        return _index
    _checked_at = time.monotonic()
    repo = CompanyRepository(db)
    latest = await repo.latest_refresh()
    if latest is not None and latest.tzinfo is None:
        latest = latest.replace(tzinfo=UTC)
    if latest is None:
        if _index.entries or force:
            _index = Index()
        log.error(
            "companies.directory_empty",
            hint="run `make companies-refresh` to download it",
        )
        return _index
    if force or _index.refreshed_at != latest:
        _index = Index.build([Entry.from_row(r) for r in await repo.all()], latest)
        log.info(
            "companies.directory_loaded",
            companies=len(_index.entries),
            refreshed_at=latest.isoformat(),
        )
    return _index
