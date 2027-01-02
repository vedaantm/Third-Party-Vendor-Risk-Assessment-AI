import re
import urllib.parse
from datetime import datetime

import requests
import yfinance as yf
from bs4 import BeautifulSoup

from app.guardrails.clean import visible_text
from app.log import get_logger
from app.services.companies.identity import VendorIdentity
from app.services.deadline import call_with_deadline
from app.services.name_matching import names_match
from app.services.ofac_screening import check_ofac

log = get_logger(__name__)

# ── Industry classification ────────────────────────────────────────────────

# Maps yfinance's freeform industry strings to the standard taxonomy
# the RAG layer uses for benchmark retrieval.
_YFINANCE_INDUSTRY_MAP = {
    "information technology services": "IT Services",
    "it services":                     "IT Services",
    "computer services":               "IT Services",
    "business process outsourcing":    "IT Services",
    "technology services":             "IT Services",
    "consulting":                      "IT Services",
    # "software—application":            "Software",
    "software\u2014application":        "Software",
    "software - application":           "Software",
    "software application":            "Software",
    "software infrastructure":         "Software",
    "cloud computing":                 "Software",
    "internet content & information":  "Software",
    "internet security":               "Cybersecurity",
    "cybersecurity":                   "Cybersecurity",
    "financial services":              "Financial Services",
    "banks":                           "Financial Services",
    "insurance":                       "Financial Services",
    "asset management":                "Financial Services",
    "capital markets":                 "Financial Services",
    "healthcare":                      "Healthcare",
    "biotechnology":                   "Healthcare",
    "pharmaceutical":                  "Healthcare",
    "medical devices":                 "Healthcare",
    "health information services":     "Healthcare",
    "manufacturing":                   "Manufacturing",
    "industrial":                      "Manufacturing",
    "aerospace":                       "Manufacturing",
    "automotive":                      "Manufacturing",
    "electronic components":           "Manufacturing",
    "logistics":                       "Logistics",
    "freight":                         "Logistics",
    "shipping":                        "Logistics",
    "transportation":                  "Logistics",
    "supply chain":                    "Logistics",
    "telecom services":                "Telecommunications",
    "communication equipment":         "Telecommunications",
}

_INDUSTRY_KEYWORD_SIGNALS = {
    "IT Services":        ["it services", "technology services", "outsourcing", "bpo",
                           "it consulting", "it solutions", "managed services",
                           "digital transformation"],
    "Software":           ["software platform", "saas", "cloud platform",
                           "enterprise software", "data platform", "workflow automation",
                           "no-code", "low-code", "subscription software"],
    "Cybersecurity":      ["cybersecurity", "cyber security", "security software",
                           "threat detection", "soc 2", "compliance automation",
                           "grc", "vulnerability management", "endpoint security",
                           "compliance platform", "security compliance",
                           "audit automation", "continuous compliance",
                           "information security"],
    "Financial Services": ["financial services", "banking", "insurance", "fintech",
                           "payments", "lending", "wealth management", "trading"],
    "Healthcare":         ["healthcare", "pharma", "medical", "health", "biotech",
                           "clinical", "life sciences", "patient"],
    "Manufacturing":      ["manufacturing", "industrial", "factory", "production",
                           "hardware", "semiconductor", "electronics"],
    "Logistics":          ["logistics", "supply chain", "shipping", "freight",
                           "warehouse", "last mile", "fleet"],
    "Telecommunications": ["telecom", "wireless", "network", "broadband", "carrier",
                           "communications provider"],
    "Government":         ["government", "federal", "public sector", "defense",
                           "agency", "municipal"],
}


def _normalize_yfinance_industry(yf_industry: str) -> str:
    """
    Map yfinance's freeform industry strings (e.g. 'Software—Application')
    to the standard taxonomy used by the RAG benchmark retrieval layer.
    Returns the original string unchanged if no mapping is found — still
    useful context for agents even if not in the standard taxonomy.
    """
    if not yf_industry:
        return yf_industry
    lower = yf_industry.lower()
    for keyword, mapped in _YFINANCE_INDUSTRY_MAP.items():
        if keyword in lower:
            return mapped
    return yf_industry


def _classify_industry_fallback(company_name: str) -> str | None:
    """
    For private companies where yfinance returns no industry, classify
    via DDGS search snippets + keyword scoring.

    Deliberately avoids an LLM call — keyword matching is reliable enough
    for industry classification and doesn't burn daily token budget.
    Returns None if classification is genuinely ambiguous (score = 0).
    """
    try:
        from ddgs import DDGS
        results = DDGS().text(
            f'"{company_name}" software company what industry sector',
            max_results=8
        )
        if not results:
            return None

        combined = " ".join(
            (r.get("title", "") + " " + r.get("body", "")).lower()
            for r in results
        )

        scores = {
            industry: sum(1 for kw in keywords if kw in combined)
            for industry, keywords in _INDUSTRY_KEYWORD_SIGNALS.items()
        }

        best = max(scores, key=scores.get)
        if scores[best] > 0:
            log.info("scraper.industry_classified", vendor=company_name, industry=best,
                     score=scores[best], method="search_fallback")
            return best

        return None

    except Exception as e:
        log.warning("scraper.industry_classification_failed", vendor=company_name, error=str(e))
        return None

# ══════════════════════════════════════════════════════════
# PUBLIC FUNCTIONS
# ══════════════════════════════════════════════════════════

def scrape_vendor_financials(vendor: VendorIdentity) -> dict:
    """
    Market data from the vendor's own Yahoo symbol (ADR 0024), never from a
    search by name: an unlisted vendor has none, so it gets none.
    """
    company_name = vendor.name
    log.info("scraper.financials_started", vendor=company_name,
             company_id=vendor.company_id, symbol=vendor.yahoo_symbol)
    data    = {}
    sources = {}

    yf_data = _scrape_yfinance(vendor)
    if yf_data:
        data.update(yf_data)
        for key in yf_data:
            sources[key] = "Yahoo Finance / yfinance"
        # Normalize yfinance's freeform industry string to standard taxonomy
        if data.get("industry"):
            raw = data["industry"]
            data["industry"] = _normalize_yfinance_industry(raw)
            if data["industry"] != raw:
                log.info("scraper.industry_normalized", raw=raw, industry=data["industry"])

    years = _scrape_years_from_wikipedia(company_name)
    if years:
        data["years_in_operation"]    = years
        sources["years_in_operation"] = "Wikipedia"
        log.info("scraper.years_found", years=years, source="wikipedia")

    revenue = _scrape_revenue_macrotrends(vendor)
    if revenue:
        data.update(revenue)
        for key in revenue:
            sources[key] = "Macrotrends"
        log.info("scraper.revenue_found", fields=list(revenue.keys()), source="macrotrends")

    # Fallback: classify industry for private companies where yfinance
    # returned no industry. Without this, routes.py falls back to the
    # CLIENT's industry for the vendor — which is wrong.
    if not data.get("industry"):
        classified = _classify_industry_fallback(company_name)
        if classified:
            data["industry"] = classified
            sources["industry"] = "search-based classification (private company)"

    data["_sources"] = sources
    log.info("scraper.financials_done", vendor=company_name, fields=list(data.keys()))
    return data


def scrape_vendor_compliance(company_name: str, industry: str | None = None) -> dict:
    log.info("scraper.compliance_started", vendor=company_name)
    data = {}

    if industry:
        data["industry"] = industry

    # ofac_status / ofac_clear / ofac_matches — see ofac_screening.py
    data.update(check_ofac(company_name))
    # _scrape_certifications removed — cert detection now handled by
    # compliance_discovery.py (EDGAR + CSA STAR + FedRAMP + web fallback)
    # which routes.py calls separately and merges into compliance_data.
    data.update(_scrape_legal_news(company_name))
    data["recent_news"] = scrape_vendor_news(company_name)

    log.info("scraper.compliance_done", vendor=company_name, fields=list(data.keys()))
    return data


def scrape_vendor_news(company_name: str, max_articles: int = 5) -> list:
    log.info("scraper.news_started", vendor=company_name)

    try:
        query = company_name.replace(" ", "%20")
        url   = (
            f"https://news.google.com/rss/search?"
            f"q={query}&hl=en-US&gl=US&ceid=US:en"
        )
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            )
        }
        resp = requests.get(url, headers=headers, timeout=8)

        if resp.status_code != 200:
            return _news_fallback(company_name, max_articles)

        soup  = BeautifulSoup(resp.content, "lxml-xml")
        items = soup.find_all("item")[:max_articles]

        if not items:
            return _news_fallback(company_name, max_articles)

        articles = []
        for item in items:
            title   = item.find("title")
            desc    = item.find("description")
            source  = item.find("source")
            pubdate = item.find("pubDate")
            articles.append({
                "title":   title.get_text(strip=True)  if title   else "",
                "snippet": visible_text(desc.get_text(strip=True)) if desc else "",
                "source":  source.get_text(strip=True) if source  else "",
                "date":    pubdate.get_text(strip=True) if pubdate else "",
            })

        log.info("scraper.news_found", articles=len(articles), source="google_news")
        return articles

    except Exception as e:
        log.warning("scraper.news_failed", source="google_news", error=str(e), fallback="bing")
        return _news_fallback(company_name, max_articles)


# ══════════════════════════════════════════════════════════
# FINANCIAL SCRAPERS
# ══════════════════════════════════════════════════════════

def yahoo_names_agree(vendor: VendorIdentity, listed_name: str) -> bool:
    """
    Whether Yahoo's name for the symbol is one of the vendor's names, or
    extends one ("Toyota" ~ "Toyota Motor Corporation"). A check that the
    directory's ticker is still current, not a search: every known name
    counts, so "IBM" agrees with "International Business Machines Corporation".
    """
    return any(
        names_match(name, listed_name) or names_match(listed_name, name)
        for name in vendor.names
    )


def _scrape_yfinance(vendor: VendorIdentity) -> dict:
    company_name = vendor.name
    ticker_symbol = vendor.yahoo_symbol
    if not ticker_symbol:
        return {}
    try:
        ticker = yf.Ticker(ticker_symbol)
        info   = call_with_deadline(lambda: ticker.info)

        if not info:
            return {}

        # The directory's ticker can be out of date (reassigned after a
        # delisting): Yahoo's name for it must be one of this vendor's
        long_name = info.get("longName") or info.get("shortName") or ""
        if long_name and not yahoo_names_agree(vendor, long_name):
            log.warning("scraper.ticker_rejected", vendor=company_name,
                        symbol=ticker_symbol, listed_name=long_name)
            return {}
        log.info("scraper.ticker_confirmed", symbol=ticker_symbol, listed_name=long_name)

        result = {
            "company_name":         info.get("longName", company_name),
            "industry":             info.get("industry"),
            "current_ratio":        info.get("currentRatio"),
            "quick_ratio":          info.get("quickRatio"),
            "debt_equity_ratio":    _safe_divide(info.get("debtToEquity"), 100),
            "ebitda":               info.get("ebitda"),
            "net_margin":           round(info.get("profitMargins", 0) * 100, 2) if info.get("profitMargins") else None,
            "gross_margin":         round(info.get("grossMargins", 0) * 100, 2) if info.get("grossMargins") else None,
            "revenue_growth":       round(info.get("revenueGrowth", 0) * 100, 2) if info.get("revenueGrowth") else None,
            # Absent → dropped below, so agents see "not provided" rather than "N/A"
            "credit_rating":        info.get("creditRating"),
            "customer_count":       None,
            "top_customer_revenue": None,
            "duns_credit_score":    None,
        }

        # The currency the figures are reported in, as Yahoo states it
        # (financialCurrency: the statements'; currency: the quote's). The
        # old suffix table knew five exchanges; the directory has dozens.
        currency = info.get("financialCurrency") or info.get("currency")
        if currency and currency != "USD":
            result["currency"] = currency
            result["currency_note"] = f"Financial figures in {currency}, not USD"

        financials = None
        try:
            financials = call_with_deadline(lambda: ticker.financials)
            if financials is not None and not financials.empty:
                if "Total Revenue" in financials.index:
                    for date, val in financials.loc["Total Revenue"].items():
                        if val and str(val) != "nan":
                            result[f"revenue_{date.year}"] = int(val)
        except Exception:
            pass

        try:
            assert financials is not None  # else the block above found nothing
            ebit     = financials.loc["EBIT"].iloc[0] \
                       if "EBIT" in financials.index else None
            interest = financials.loc["Interest Expense"].iloc[0] \
                       if "Interest Expense" in financials.index else None
            if ebit and interest and interest != 0:
                result["interest_coverage"] = round(abs(ebit / interest), 2)
        except Exception:
            pass

        return {k: v for k, v in result.items() if v is not None}

    except Exception as e:
        log.warning("scraper.yfinance_failed", error=str(e))
        return {}


def _scrape_years_from_wikipedia(company_name: str) -> int:
    try:
        slug    = company_name.replace(" ", "_")
        url     = f"https://en.wikipedia.org/wiki/{slug}"
        headers = {"User-Agent": "Mozilla/5.0"}
        resp    = requests.get(url, headers=headers, timeout=6)

        if resp.status_code != 200:
            return None

        soup    = BeautifulSoup(resp.text, "html.parser")
        infobox = soup.find("table", {"class": "infobox"})

        if not infobox:
            return None

        for row in infobox.find_all("tr"):
            header = row.find("th")
            cell   = row.find("td")
            if header and cell:
                if "founded" in header.get_text(strip=True).lower() or \
                   "inception" in header.get_text(strip=True).lower():
                    match = re.search(
                        r"\b(1[89]\d{2}|20[0-2]\d)\b",
                        cell.get_text(strip=True)
                    )
                    if match:
                        return datetime.now().year - int(match.group(1))
        return None

    except Exception as e:
        log.warning("scraper.wikipedia_failed", error=str(e))
        return None


def _scrape_revenue_macrotrends(vendor: VendorIdentity) -> dict:
    # Macrotrends covers US listings, in USD: a symbol with an exchange
    # suffix (TCS.NS) has no page there
    company_name = vendor.name
    ticker_symbol = vendor.yahoo_symbol
    if not ticker_symbol or "." in ticker_symbol:
        return {}
    try:

        slug = company_name.lower().replace(" ", "-")
        url  = (
            f"https://www.macrotrends.net/stocks/charts/"
            f"{ticker_symbol}/{slug}/revenue"
        )
        headers = {"User-Agent": "Mozilla/5.0"}
        resp    = requests.get(url, headers=headers, timeout=8)

        if resp.status_code != 200:
            return {}

        soup = BeautifulSoup(resp.text, "html.parser")
        data = {}

        for table in soup.find_all("table"):
            for row in table.find_all("tr"):
                cols = row.find_all("td")
                if len(cols) >= 2:
                    year_match = re.search(
                        r"(20\d{2})", cols[0].get_text(strip=True)
                    )
                    if year_match:
                        val = _parse_dollar(cols[1].get_text(strip=True))
                        if val:
                            data[f"revenue_{year_match.group(1)}"] = val
        return data

    except Exception as e:
        log.warning("scraper.macrotrends_failed", error=str(e))
        return {}


# Credit rating: there is no reliable free source. The old Yahoo quote-page
# scrape regex-matched the first capital "A"/"B" anywhere on the page, so it
# reported a rating for almost every company. Removed — agents now see
# credit_rating only when yfinance actually provides one.


# ══════════════════════════════════════════════════════════
# COMPLIANCE SCRAPERS
# ══════════════════════════════════════════════════════════

def _scrape_certifications(company_name: str) -> dict:
    certs_found   = []
    certs_sources = {}

    cert_map = {
        "iso/iec 27001": "ISO27001",
        "iso 27001":     "ISO27001",
        "iso27001":      "ISO27001",
        "iso 9001":      "ISO9001",
        "iso 14001":     "ISO14001",
        "iso 45001":     "ISO45001",
        "iso 27701":     "ISO27701",
        "iso 22301":     "ISO22301",
        "soc 2":         "SOC2_Type2",
        "soc2":          "SOC2_Type2",
        "soc 1":         "SOC1",
        "gdpr":          "GDPR",
        "pci dss":       "PCI_DSS",
        "pci-dss":       "PCI_DSS",
        "hipaa":         "HIPAA",
        "fedramp":       "FedRAMP",
        "ccpa":          "CCPA",
        "csa star":      "CSA_STAR",
    }

    # ── Source 1: Certipedia ──────────────────────────────
    try:
        url  = f"https://www.certipedia.com/search?q={company_name.replace(' ', '+')}"
        resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=6)
        text = resp.text.lower()
        for keyword, cert in cert_map.items():
            if keyword in text and cert not in certs_found:
                certs_found.append(cert)
                certs_sources[cert] = "Certipedia"
                log.info("scraper.cert_found", cert=cert, source="certipedia")
    except Exception as e:
        log.warning("scraper.certipedia_failed", error=str(e))

    # ── Source 2: DuckDuckGo → company's own compliance pages ──
    compliance_urls = _find_compliance_urls(company_name)
    log.info("scraper.compliance_pages", pages=len(compliance_urls))

    for url in compliance_urls:
        try:
            resp = requests.get(
                url, headers={"User-Agent": "Mozilla/5.0"}, timeout=6
            )
            if resp.status_code != 200:
                continue
            text      = resp.text.lower()
            found_here = []
            for keyword, cert in cert_map.items():
                if keyword in text and cert not in certs_found:
                    certs_found.append(cert)
                    certs_sources[cert] = url
                    found_here.append(cert)
            if found_here:
                log.info("scraper.cert_found", certs=found_here, url=url)
        except Exception:
            continue

    # ── Source 3: BSI ─────────────────────────────────────
    try:
        url  = (
            f"https://www.bsigroup.com/en-GB/validate-bsi-issued-certificates/"
            f"?q={company_name.replace(' ', '%20')}"
        )
        resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=6)
        text = resp.text.lower()
        for keyword, cert in cert_map.items():
            if keyword in text and cert not in certs_found:
                certs_found.append(cert)
                certs_sources[cert] = "BSI Group"
                log.info("scraper.cert_found", cert=cert, source="bsi")
    except Exception as e:
        log.warning("scraper.bsi_failed", error=str(e))

    log.info("scraper.certs_total", certs=certs_found)
    return {
        "certifications_found":   certs_found,
        "certifications_sources": certs_sources,
    }


def _find_compliance_urls(company_name: str) -> list:
    """
    Uses DuckDuckGo to dynamically find any company's
    compliance/trust pages. No hardcoding — works for any vendor.
    """
    urls = []
    company_domain = company_name.lower().split()[0]

    try:
        queries = [
            f"{company_name} ISO27001 SOC2 GDPR compliance certifications",
            f"{company_name} trust center security compliance",
        ]
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            )
        }
        compliance_keywords = [
            "trust", "compliance", "security",
            "certif", "gdpr", "privacy", "iso"
        ]

        for query in queries:
            resp = requests.post(
                f"https://html.duckduckgo.com/html/?q={query.replace(' ', '+')}",
                headers=headers,
                timeout=8
            )
            if resp.status_code != 200:
                continue

            soup = BeautifulSoup(resp.text, "html.parser")

            # Extract from result__url tags
            for a in soup.find_all("a", class_="result__url"):
                href = a.get("href", "").strip()
                if not href.startswith("http"):
                    href = "https://" + href
                if (
                    any(k in href.lower() for k in compliance_keywords)
                    and company_domain in href.lower()
                    and href not in urls
                ):
                    urls.append(href)
                    log.debug("scraper.compliance_url_found", url=href)

            # Extract from result__a tags (unwrap DuckDuckGo redirects)
            for a in soup.find_all("a", class_="result__a"):
                href = a.get("href", "")
                if "uddg=" in href:
                    params = urllib.parse.parse_qs(
                        urllib.parse.urlparse(href).query
                    )
                    real = params.get("uddg", [""])[0]
                    if real:
                        href = urllib.parse.unquote(real)
                if (
                    href.startswith("http")
                    and any(k in href.lower() for k in compliance_keywords)
                    and company_domain in href.lower()
                    and href not in urls
                ):
                    urls.append(href)
                    log.debug("scraper.compliance_url_found", url=href)

            if len(urls) >= 3:
                break

    except Exception as e:
        log.warning("scraper.duckduckgo_failed", error=str(e))

    return urls[:5]


def _scrape_legal_news(company_name: str) -> dict:
    try:
        query   = f"{company_name} lawsuit fine SEC violation 2023 2024"
        url     = f"https://www.google.com/search?q={query.replace(' ', '+')}"
        headers = {"User-Agent": "Mozilla/5.0"}
        resp    = requests.get(url, headers=headers, timeout=5)
        text    = resp.text.lower()

        red_flags = []
        signals = {
            f"{company_name.lower()} sec violation":    "SEC regulatory violation detected in news",
            f"{company_name.lower()} class action":     "Class action lawsuit mentioned in news",
            f"{company_name.lower()} data breach":      "Data breach mentioned in news",
            f"{company_name.lower()} criminal charges": "Criminal charges mentioned in news",
            f"{company_name.lower()} ftc":              "FTC regulatory action detected in news",
        }
        for keyword, flag in signals.items():
            if keyword in text:
                red_flags.append(flag)

        return {"news_red_flags": red_flags} if red_flags else {}

    except Exception:
        return {}


def _news_fallback(company_name: str, max_articles: int = 5) -> list:
    try:
        query = company_name.replace(" ", "+")
        url   = f"https://www.bing.com/news/search?q={query}&format=RSS"
        resp  = requests.get(
            url, headers={"User-Agent": "Mozilla/5.0"}, timeout=8
        )
        soup     = BeautifulSoup(resp.content, "lxml-xml")
        articles = []

        for item in soup.find_all("item")[:max_articles]:
            title = item.find("title")
            desc  = item.find("description")
            if title:
                articles.append({
                    "title":   title.get_text(strip=True),
                    "snippet": visible_text(desc.get_text(strip=True)) if desc else "",
                    "source":  "Bing News",
                    "date":    "",
                })

        log.info("scraper.news_found", articles=len(articles), source="bing")
        return articles

    except Exception as e:
        log.warning("scraper.news_failed", source="bing", error=str(e))
        return []


# ══════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════

def _parse_dollar(text: str) -> float:
    text = text.replace("$", "").replace(",", "").strip()
    try:
        if "B" in text:
            return float(text.replace("B", "")) * 1_000_000_000
        elif "M" in text:
            return float(text.replace("M", "")) * 1_000_000
        elif "K" in text:
            return float(text.replace("K", "")) * 1_000
        return float(text)
    except Exception:
        return None


def _safe_divide(val, divisor):
    try:
        return round(val / divisor, 4) if val else None
    except Exception:
        return None