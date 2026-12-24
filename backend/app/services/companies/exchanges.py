# backend/app/services/companies/exchanges.py

"""
Stock exchanges the company directory knows how to price (ADR 0023).

Wikidata names each listing's exchange by its item id (Q13677 is the New
York Stock Exchange) but rarely gives the exchange's MIC, and Yahoo
Finance (where financials come from) wants its own symbol form: "6758.T"
in Tokyo, "0700.HK" in Hong Kong, "BRK-B" in New York. This table is that
mapping, written out by hand for the exchanges that hold about 95% of the
directory's listings (measured on the 2026-12-23 Wikidata extract).

An exchange not in the table, or with yahoo_suffix None, still lists the
company: its identity and ticker are known, but no Yahoo symbol is made
for it, so financials come from another listing or are reported missing.
Nothing is guessed.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Exchange:
    name: str
    mic: str  # ISO 10383 operating MIC
    country: str  # ISO 3166-1 alpha-2
    yahoo_suffix: str | None  # None: no Yahoo symbol for this exchange
    pad: int = 0  # numeric tickers zero-padded to this width (Hong Kong: 4)
    class_dash: bool = (
        False  # share classes "ERIC B" written "ERIC-B" (Nordic exchanges)
    )


# Wikidata item id -> exchange. Order matters: it is the tie-break when a
# company has several listings and none is in its home country (see
# directory.primary_listing).
EXCHANGES: dict[str, Exchange] = {
    "Q13677": Exchange("New York Stock Exchange", "XNYS", "US", ""),
    "Q82059": Exchange("Nasdaq", "XNAS", "US", ""),
    "Q171240": Exchange("London Stock Exchange", "XLON", "GB", ".L"),
    "Q217475": Exchange("Tokyo Stock Exchange", "XJPX", "JP", ".T"),
    "Q151139": Exchange("Frankfurt Stock Exchange", "XFRA", "DE", ".DE"),
    "Q2385849": Exchange("Euronext Paris", "XPAR", "FR", ".PA"),
    "Q478720": Exchange("Euronext Amsterdam", "XAMS", "NL", ".AS"),
    "Q1146518": Exchange("Euronext Brussels", "XBRU", "BE", ".BR"),
    "Q936563": Exchange("Borsa Italiana", "XMIL", "IT", ".MI"),
    "Q617426": Exchange("Madrid Stock Exchange", "XMAD", "ES", ".MC"),
    "Q661834": Exchange("SIX Swiss Exchange", "XSWX", "CH", ".SW"),
    "Q1019992": Exchange("Nasdaq Stockholm", "XSTO", "SE", ".ST", class_dash=True),
    "Q1019983": Exchange("Nasdaq Copenhagen", "XCSE", "DK", ".CO", class_dash=True),
    "Q581755": Exchange("Nasdaq Helsinki", "XHEL", "FI", ".HE", class_dash=True),
    "Q909158": Exchange("Oslo Stock Exchange", "XOSL", "NO", ".OL", class_dash=True),
    "Q59551": Exchange("Warsaw Stock Exchange", "XWAR", "PL", ".WA"),
    "Q818723": Exchange("Toronto Stock Exchange", "XTSE", "CA", ".TO"),
    "Q732670": Exchange("Australian Securities Exchange", "XASX", "AU", ".AX"),
    "Q627019": Exchange("New Zealand Exchange", "XNZE", "NZ", ".NZ"),
    "Q496672": Exchange("Hong Kong Stock Exchange", "XHKG", "HK", ".HK", pad=4),
    "Q739514": Exchange("Shanghai Stock Exchange", "XSHG", "CN", ".SS"),
    "Q517750": Exchange("Shenzhen Stock Exchange", "XSHE", "CN", ".SZ"),
    "Q548621": Exchange("Taiwan Stock Exchange", "XTAI", "TW", ".TW"),
    "Q5598539": Exchange("Taipei Exchange", "ROCO", "TW", ".TWO"),
    "Q495372": Exchange("Korea Exchange (KOSPI)", "XKRX", "KR", ".KS"),
    "Q491503": Exchange("KOSDAQ", "XKOS", "KR", ".KQ"),
    "Q638740": Exchange("National Stock Exchange of India", "XNSE", "IN", ".NS"),
    "Q1515558": Exchange("Singapore Exchange", "XSES", "SG", ".SI"),
    "Q43335": Exchange("Bursa Malaysia", "XKLS", "MY", ".KL"),
    "Q1330208": Exchange("Stock Exchange of Thailand", "XBKK", "TH", ".BK"),
    "Q1661737": Exchange("Indonesia Stock Exchange", "XIDX", "ID", ".JK"),
    "Q1507974": Exchange("Tel Aviv Stock Exchange", "XTAE", "IL", ".TA"),
    "Q2006583": Exchange("Saudi Exchange (Tadawul)", "XSAU", "SA", ".SR"),
    "Q627514": Exchange("Johannesburg Stock Exchange", "XJSE", "ZA", ".JO"),
    "Q796297": Exchange("B3 (São Paulo)", "BVMF", "BR", ".SA"),
    "Q891561": Exchange("Santiago Stock Exchange", "XSGO", "CL", ".SN"),
    "Q1930860": Exchange("OTC Markets", "OTCM", "US", ""),
    # Listed here so the directory knows them, but Yahoo has no usable
    # symbol form for them (or none this project has checked): no guess
    # Measured 2026-12-23: 500325.BO and 507685.BO return no data; the
    # company's NSE listing is used instead
    "Q638398": Exchange("BSE (Bombay Stock Exchange)", "XBOM", "IN", None),
    "Q1188840": Exchange("Nagoya Stock Exchange", "XNGO", "JP", None),
    "Q6529599": Exchange("Nepal Stock Exchange", "XNEP", "NP", None),
    "Q2227403": Exchange("Hanoi Stock Exchange", "HSTC", "VN", None),
    "Q2632892": Exchange("Moscow Exchange", "MISX", "RU", None),
    "Q140388": Exchange("Zagreb Stock Exchange", "XZAG", "HR", None),
    "Q2359996": Exchange("Colombo Stock Exchange", "XCOL", "LK", None),
    "Q842108": Exchange("Euronext (unspecified market)", "XPAR", "FR", None),
}

# The SEC's exchange names (company_tickers_exchange.json) -> Wikidata ids
SEC_EXCHANGES: dict[str, str] = {
    "NYSE": "Q13677",
    "Nasdaq": "Q82059",
    "OTC": "Q1930860",
}

US_MAJOR = frozenset({"Q13677", "Q82059"})


def yahoo_symbol(ticker: str, exchange_id: str) -> str | None:
    """The Yahoo Finance symbol for a listing, or None when there is no sure one."""
    exchange = EXCHANGES.get(exchange_id)
    ticker = ticker.strip()
    if exchange is None or exchange.yahoo_suffix is None or not ticker:
        return None
    if exchange.class_dash:
        ticker = "-".join(ticker.split())  # "ERIC B" -> "ERIC-B" (measured)
    if " " in ticker or "/" in ticker:
        return None  # e.g. "BRK A" in New York: not a form Yahoo takes as is
    if exchange.pad and ticker.isdigit():
        ticker = ticker.zfill(exchange.pad)
    if exchange.yahoo_suffix == "":
        # US class shares: Yahoo writes BRK.B as BRK-B
        return ticker.upper().replace(".", "-")
    return f"{ticker.upper()}{exchange.yahoo_suffix}"
