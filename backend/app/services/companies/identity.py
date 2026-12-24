"""
Which company an evaluation is about, fixed before it starts (ADR 0024).

The user picks the vendor from the company directory (ADR 0023), or says
it is not listed. That choice becomes a VendorIdentity, and every
collector reads its identifiers from it: the Yahoo symbol, the SEC
number (CIK), the website. No collector looks the company up by name,
so nothing is guessed after the user has chosen.

Three kinds:

  listed      in the directory: stock listings, maybe a CIK and a website
  registered  a GLEIF legal entity: legal name, country and LEI only
  unlisted    the user said it is not listed, or the directory does not
              know the name: evaluated by name, without stock-market or
              SEC data
"""

from dataclasses import asdict, dataclass

from app.services.companies.directory import (
    Entry,
    host,
    normalise,
    primary_listing,
    primary_website,
)

UNLISTED = "unlisted"  # the company_id a request sends for "not listed"
KINDS = ("listed", "registered", "unlisted")


@dataclass(frozen=True)
class VendorIdentity:
    kind: str
    name: str  # the name it is evaluated under
    company_id: str | None = None  # None only for an unlisted vendor
    names: tuple[str, ...] = ()  # every name it is known by, name first
    country: str | None = None
    yahoo_symbol: str | None = None
    exchange: str | None = None
    ticker: str | None = None
    cik: str | None = None
    lei: str | None = None
    domain: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"unknown identity kind {self.kind!r}")
        if (self.kind == "unlisted") != (self.company_id is None):
            raise ValueError("only an unlisted vendor has no company_id")

    @property
    def cache_key(self) -> str:
        """What evaluations of the same company share, e.g. the certification cache."""
        return (
            self.company_id or f"{UNLISTED}:{normalise(self.name) or self.name.lower()}"
        )

    def is_named(self, text: str) -> bool:
        """Whether text is one of this company's names (legal suffixes, case and punctuation aside)."""
        wanted = normalise(text)
        return bool(wanted) and any(normalise(n) == wanted for n in self.names)

    def as_dict(self) -> dict:
        d = asdict(self)
        d["names"] = list(self.names)
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "VendorIdentity":
        return cls(**{**d, "names": tuple(d.get("names") or ())})


def unlisted(name: str) -> VendorIdentity:
    name = " ".join(name.split())
    return VendorIdentity(kind="unlisted", name=name, names=(name,))


def listed(entry: Entry) -> VendorIdentity:
    primary = primary_listing(entry) or {}
    return VendorIdentity(
        kind="listed",
        name=entry.name,
        company_id=entry.company_id,
        names=entry.names or (entry.name,),
        country=entry.country,
        yahoo_symbol=primary.get("yahoo_symbol"),
        exchange=primary.get("exchange"),
        ticker=primary.get("ticker"),
        cik=entry.cik,
        lei=entry.lei,
        domain=host(primary_website(entry) or ""),
    )


def registered(company: dict) -> VendorIdentity:
    """From gleif.get()'s answer."""
    names = tuple(dict.fromkeys([company["name"], *company.get("also_known_as", [])]))
    return VendorIdentity(
        kind="registered",
        name=company["name"],
        company_id=company["company_id"],
        names=names,
        country=company.get("country"),
        lei=company.get("lei"),
    )
