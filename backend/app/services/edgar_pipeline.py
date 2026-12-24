# backend/app/services/edgar_pipeline.py

"""
SEC EDGAR-based certification discovery.

The filing is the vendor's own: its CIK comes from the company the user
picked (ADR 0024), never from a search by ticker or name, which once
resolved "IBM" to IBM Credit LLC. The SEC's registered name is still
checked against the vendor's names before the filing is used.

Fix 2: Regulatory filter — GDPR, CCPA, SOX, FCPA moved to
regulatory_frameworks_disclosed, never certifications_found.
"""

import re

import requests
from bs4 import BeautifulSoup

from app.log import get_logger
from app.services.certs.judge import judge_pages
from app.services.certs.patterns import Page
from app.services.companies.identity import VendorIdentity
from app.services.name_matching import names_match

log = get_logger(__name__)

EDGAR_HEADERS = {"User-Agent": "VendorRiskPlatform research-contact@example.com"}

ANNUAL_FILING_FORMS = ("10-K", "20-F")

SEARCH_TERMS = [
    "ISO 27001", "ISO/IEC 27001", "ISO27001",
    "ISO 27701", "ISO/IEC 27701", "ISO27701",
    "ISO 27017", "ISO/IEC 27017",
    "ISO 27018", "ISO/IEC 27018",
    "ISO 9001", "ISO9001",
    "ISO 14001", "ISO14001",
    "ISO 45001", "ISO45001",
    "ISO 13485", "ISO13485",
    "ISO 22301", "ISO22301",
    "ISO 20000", "ISO20000",
    "ISO 42001", "ISO42001",
    "SOC 1", "SOC1", "SOC Type I",
    "SOC 2", "SOC2", "SOC Type II",
    "SOC 3", "SOC3",
    "SSAE 18", "ISAE 3402",
    "GDPR", "CCPA", "HIPAA",
    "PCI DSS", "PCI-DSS",
    "FedRAMP",
    "NIST CSF", "NIST Cybersecurity Framework",
    "CSA STAR",
    "SOX", "Sarbanes-Oxley",
    "FCPA",
]

WINDOW_RADIUS = 750
MAX_HITS_PER_TERM = 2
MAX_TOTAL_CHARS = 8000 #previously 12000



def _registered_name_agrees(vendor: VendorIdentity, registered_name: str) -> bool:
    return any(
        names_match(name, registered_name) or names_match(registered_name, name)
        for name in vendor.names
    )


def _fetch_and_validate_submissions(
    cik: str, vendor: VendorIdentity
) -> tuple[str | None, dict | None]:
    """
    The SEC's submissions for a CIK: (registered_name, latest annual filing),
    or (None, None) when the registered name is none of the vendor's names
    (a CIK out of date in the directory's sources).
    """
    company_name = vendor.name
    try:
        resp = requests.get(
            f"https://data.sec.gov/submissions/CIK{cik}.json",
            headers=EDGAR_HEADERS, timeout=15,
        )
        data = resp.json()
        registered_name = data.get("name", "")

        if not _registered_name_agrees(vendor, registered_name):
            log.warning("edgar.cik_rejected", cik=cik, registered_name=registered_name, vendor=company_name)
            return None, None

        log.info("edgar.cik_validated", cik=cik, registered_name=registered_name)

        recent = data.get("filings", {}).get("recent", {})
        forms = recent.get("form", [])
        dates = recent.get("filingDate", [])
        accessions = recent.get("accessionNumber", [])
        docs = recent.get("primaryDocument", [])

        for form, date, accession, doc in zip(forms, dates, accessions, docs):
            if form in ANNUAL_FILING_FORMS:
                accession_clean = accession.replace("-", "")
                url = (
                    f"https://www.sec.gov/Archives/edgar/data/"
                    f"{int(cik)}/{accession_clean}/{doc}"
                )
                return registered_name, {"url": url, "form": form, "filing_date": date}

        return registered_name, None

    except Exception as e:
        log.warning("edgar.submissions_failed", cik=cik, error=str(e))
        return None, None


def _resolve_cik(
    vendor: VendorIdentity,
) -> tuple[str | None, str | None, dict | None]:
    """
    (cik, registered_name, latest_annual_filing), or (None, None, None).
    Only the CIK the vendor's identity carries is used: a vendor without
    one (unlisted, or not an SEC filer) has no EDGAR filing to read, and
    searching EDGAR by name would attach another company's 10-K.
    """
    if not vendor.cik:
        return None, None, None
    name, filing = _fetch_and_validate_submissions(vendor.cik, vendor)
    if not name:
        return None, None, None
    return vendor.cik, name, filing


def _fetch_filing_text(url: str) -> str:
    resp = requests.get(url, headers=EDGAR_HEADERS, timeout=30)
    soup = BeautifulSoup(resp.text, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    return " ".join(soup.get_text(separator=" ").split())


def _extract_relevant_windows(text: str) -> str:
    windows = []
    for term in SEARCH_TERMS:
        hits = list(re.finditer(re.escape(term), text, re.IGNORECASE))
        for m in hits[:MAX_HITS_PER_TERM]:
            start = max(0, m.start() - WINDOW_RADIUS)
            end = min(len(text), m.end() + WINDOW_RADIUS)
            windows.append((start, end))

    if not windows:
        return ""

    windows.sort()
    merged = [windows[0]]
    for start, end in windows[1:]:
        last_start, last_end = merged[-1]
        if start <= last_end:
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))

    pieces = []
    total = 0
    for start, end in merged:
        piece = text[start:end]
        if total + len(piece) > MAX_TOTAL_CHARS:
            break
        pieces.append(piece)
        total += len(piece)

    return "\n---\n".join(pieces)


async def discover_certifications_from_edgar(vendor: VendorIdentity) -> dict:
    company_name = vendor.name
    empty = {
        "certifications_found": [], "evidence": [],
        "regulatory_frameworks_disclosed": [],
        "uncertain": [], "explicitly_not_mentioned": [],
        "sources_checked": [],
        "edgar_cik": None, "edgar_filing_url": None,
    }

    cik, registered_name, filing = _resolve_cik(vendor)

    if not cik:
        log.info("edgar.no_cik", vendor=company_name)
        return empty

    log.info("edgar.cik_resolved", vendor=company_name, cik=cik, registered_name=registered_name)

    if not filing:
        log.info("edgar.no_annual_filing", cik=cik)
        return {**empty, "edgar_cik": cik}

    log.info("edgar.filing_selected", form=filing["form"], filed=filing["filing_date"], url=filing["url"])
    full_text = _fetch_filing_text(filing["url"])
    relevant_text = _extract_relevant_windows(full_text)

    if not relevant_text:
        log.info("edgar.no_compliance_terms", url=filing["url"])
        return {
            **empty,
            "sources_checked": [filing["url"]],
            "edgar_cik": cik,
            "edgar_filing_url": filing["url"],
        }

    # The 10-K's compliance passages go through the same pattern scan and
    # judge as web pages (ADR 0020): risk-factor language such as "if we
    # lose FedRAMP authorization" is not a claim to hold it.
    result = await judge_pages(registered_name or company_name,
                               [Page(filing["url"], relevant_text)])

    result["sources_checked"] = [filing["url"]]
    result["edgar_cik"] = cik
    result["edgar_filing_url"] = filing["url"]
    return result